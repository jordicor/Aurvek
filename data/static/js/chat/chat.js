/* chat.js */

let oldestLoadedMessageId = null;
let limit = 25;
let initialLoad = true;
let isLoading = false;
let isLoadingConversations = false;
let allMessagesLoaded = false;
let allConversationsLoaded = false;
let oldestLoadedActivity = null;
let oldestLoadedId = null;
let currentAbortController = null;
let conversationViewGeneration = 0;
let currentChatView = 'conversation';
let activeMessageLoad = null;
let activeBookmarksLoad = null;
let conversationDetailsController = null;
let controller = null;
let currentTimer = null;
let lastSelectedConversationId = null;
var botname = "bot";
const limitMessage = 25;
const processedMessageIds = new Set();
const reasoningSelections = new Map();
let isCurrentConversationLocked = false;
let currentConversationIncognito = false;
let incognitoSavePromise = null;
let incognitoClosePromise = null;
let userStopped = false;
let currentProviderHealth = null;
let currentMemoryHealth = null;
let backgroundUpdates = null;

function stopBackgroundUpdates() {
    if (backgroundUpdates) {
        backgroundUpdates.controller.abort();
        clearTimeout(backgroundUpdates.retry);
        backgroundUpdates = null;
    }
}

function followBackgroundUpdates(conversationId, messages) {
    if (!window.applicationConversation || !conversationIdsMatch(window.applicationConversation.id, conversationId)) {
        stopBackgroundUpdates();
        return;
    }
    if (backgroundUpdates && conversationIdsMatch(backgroundUpdates.conversationId, conversationId)) return;
    stopBackgroundUpdates();
    const state = {conversationId, controller: new AbortController(), after: Math.max(0, ...messages.map(item => Number(item.id))),
        target: 0, retry: null, reader: null, failures: 0, pending: false, refreshing: false};
    backgroundUpdates = state;

    async function connect() {
        try {
            const response = await fetch(`/api/conversations/${conversationId}/background-updates?after_id=${state.after}`,
                {signal: state.controller.signal, cache: 'no-store'});
            if (!response.ok) {
                if (response.status < 500) {
                    if (backgroundUpdates === state) stopBackgroundUpdates();
                    return;
                }
                throw new Error('Background message service is unavailable');
            }
            const reader = response.body.getReader();
            state.reader = reader;
            const decoder = new TextDecoder();
            let buffer = '';
            try {
                while (backgroundUpdates === state) {
                    const {value, done} = await reader.read();
                    if (done) break;
                    buffer += decoder.decode(value, {stream: true});
                    let boundary;
                    while ((boundary = buffer.indexOf('\n\n')) !== -1) {
                        const event = buffer.slice(0, boundary);
                        buffer = buffer.slice(boundary + 2);
                        if (!event.startsWith('data: ')) {
                            if (!state.pending) state.failures = 0;
                            continue;
                        }
                        const messageId = Number(event.slice(6));
                        if (!Number.isSafeInteger(messageId) || messageId <= state.after) continue;
                        state.target = Math.max(state.target, messageId);
                        state.pending = true;
                        await refreshBackgroundMessages();
                    }
                }
            } finally {
                if (state.reader === reader) state.reader = null;
                reader.releaseLock();
            }
        } catch (error) {
            if (error.name === 'AbortError') return;
            console.error('Background message connection failed:', error);
        }
        if (backgroundUpdates === state && ++state.failures <= 3) {
            state.retry = setTimeout(connect, 5000);
        }
    }
    void connect();
}

async function refreshBackgroundMessages() {
    const state = backgroundUpdates;
    if (!state?.pending || state.refreshing || !conversationIdsMatch(currentConversationId, state.conversationId) || isLoading ||
        document.getElementById('send-button')?.dataset.streaming === 'true') return;
    const target = state.target;
    state.refreshing = true;
    try {
        const loaded = await refreshActiveConversation();
        if (backgroundUpdates !== state) return;
        if (!loaded) {
            // Reconnect through the existing bounded policy using the last
            // displayed cursor, so a failed history request cannot lose an alert.
            if (state.reader) await state.reader.cancel();
            return;
        }
        state.after = target;
        state.pending = state.target > target;
        state.failures = 0;
    } finally {
        state.refreshing = false;
    }
    if (state.pending) queueMicrotask(() => void refreshBackgroundMessages());
}

function notifyConversationChannelControls() {
    if (backgroundUpdates && !conversationIdsMatch(backgroundUpdates.conversationId, currentConversationId)) stopBackgroundUpdates();
    window.dispatchEvent(new CustomEvent('aurvek:conversation-changed', {
        detail: {
            conversationId: typeof currentConversationId === 'undefined'
                ? null
                : currentConversationId
        }
    }));
}

function conversationIdsMatch(left, right) {
    return left !== null && left !== undefined &&
        right !== null && right !== undefined &&
        String(left) === String(right);
}

function getConversationViewGeneration() {
    return conversationViewGeneration;
}

function isCurrentConversationViewGeneration(generation) {
    return generation === conversationViewGeneration;
}

function isCurrentConversationView(conversationId, generation) {
    return generation === conversationViewGeneration &&
        conversationIdsMatch(currentConversationId, conversationId);
}

function abortActiveMessageLoad() {
    if (activeMessageLoad?.controller) {
        activeMessageLoad.controller.abort();
    } else if (currentAbortController) {
        currentAbortController.abort();
    }
    activeMessageLoad = null;
    currentAbortController = null;
    isLoading = false;
}

function releaseActiveMessageLoad(loadState, enableControls = false) {
    if (activeMessageLoad !== loadState) {
        return false;
    }
    activeMessageLoad = null;
    if (currentAbortController === loadState.controller) {
        currentAbortController = null;
    }
    isLoading = false;
    if (enableControls &&
        isCurrentConversationView(loadState.conversationId, loadState.generation)) {
        enableInputControls();
    }
    return true;
}

function abortActiveBookmarksLoad() {
    if (activeBookmarksLoad?.controller) {
        activeBookmarksLoad.controller.abort();
    }
    activeBookmarksLoad = null;
}

function beginConversationViewTransition() {
    currentChatView = 'conversation';
    conversationViewGeneration += 1;
    setCurrentProviderHealth(null);
    currentModelAvailability = null;
    refreshModelAvailabilityBanner();
    const promptAvatar = document.getElementById('chat-title-avatar');
    if (promptAvatar) promptAvatar.disabled = true;
    const promptModal = document.getElementById('promptInfoModal');
    if (promptModal) bootstrap.Modal.getInstance(promptModal)?.hide();
    abortActiveMessageLoad();
    abortActiveBookmarksLoad();
    if (conversationDetailsController) {
        conversationDetailsController.abort();
        conversationDetailsController = null;
    }
    if (window.modelSelector?.cancelPendingRequest) {
        window.modelSelector.cancelPendingRequest();
    }
    if (window.extensionSelector?.cancelPendingRequest) {
        window.extensionSelector.cancelPendingRequest();
    }
    if (window.AurvekScratchpad?.cancelPendingRequest) {
        window.AurvekScratchpad.cancelPendingRequest();
    }
    return conversationViewGeneration;
}

// Auto-scroll state management
let isUserScrolledUp = false;
const SCROLL_THRESHOLD = 100; // px from bottom to consider "locked" to bottom

function isNearBottom(element) {
    return element.scrollHeight - element.scrollTop - element.clientHeight < SCROLL_THRESHOLD;
}

function scrollToBottomIfNeeded() {
    const chatWindow = document.getElementById('chat-window');
    if (!isUserScrolledUp) {
        chatWindow.scrollTop = chatWindow.scrollHeight;
    }
}

// Web Search Toggle state
let webSearchEnabled = true;   // User preference (default ON)
let webSearchAllowed = true;   // Prompt allows web search
let webSearchForced = false;   // Prompt forces web search always on

function providerHealthShouldSurface(health) {
    return !!(health && ['suspected', 'degraded', 'recovering'].includes(health.status));
}

function providerHealthFallbackMessage(health) {
    if (!health) return '';
    const providerName = health.provider_name || window.AurvekI18n.t('chat.provider_selected');
    if (health.source === 'official_status') {
        return window.AurvekI18n.t('chat.provider_official', { provider: providerName });
    }
    return window.AurvekI18n.t('chat.provider_detected', { provider: providerName });
}

function setCurrentProviderHealth(health, llmId = null) {
    const activeLlmId = getCurrentConversationLlmIdForUi();
    if (llmId != null && activeLlmId != null && Number(llmId) !== Number(activeLlmId)) {
        return;
    }
    currentProviderHealth = health || null;
    renderProviderHealthBanner();
}

function renderProviderHealthBanner() {
    const banner = document.getElementById('provider-health-banner');
    const textEl = document.getElementById('provider-health-banner-text');
    if (!banner || !textEl) return;

    if (!providerHealthShouldSurface(currentProviderHealth)) {
        banner.style.display = 'none';
        textEl.textContent = '';
        return;
    }

    textEl.textContent = providerHealthFallbackMessage(currentProviderHealth);
    banner.style.display = 'flex';
}

function escapeProviderHealthHtml(value) {
    if (typeof escapeHtml === 'function') {
        return escapeHtml(value);
    }
    return String(value || '').replace(/[&<>"']/g, (char) => ({
        '&': '&amp;',
        '<': '&lt;',
        '>': '&gt;',
        '"': '&quot;',
        "'": '&#039;'
    }[char]));
}

function showProviderAwareError(title, message, source = null) {
    if (window.AurvekEmbed) {
        NotificationModal.error(() => window.AurvekI18n.t('chat.ai_error'),
            () => embeddedErrorText(source));
        window.AurvekEmbed.emit('error', { code: 'operation_failed' });
        return;
    }
    const health = source?.provider_health || source || currentProviderHealth;
    if (!providerHealthShouldSurface(health)) {
        NotificationModal.error(title, String(message || ''));
        return;
    }

    setCurrentProviderHealth(health);
    const note = providerHealthFallbackMessage(health);
    const html = `${escapeProviderHealthHtml(message || '')}<span class="provider-health-modal-note">${escapeProviderHealthHtml(note)}</span>`;
    NotificationModal.error(title, html, { allowHtml: true });
}

function embeddedErrorKey(payload) {
    const code = payload?.error_code || payload?.code;
    const hostKeys = { api_keys_required: 'embed.keys', insufficient_balance: 'embed.balance',
        expected_llm_id_required: 'embed.error', conversation_model_changed: 'embed.error' };
    if (Object.prototype.hasOwnProperty.call(hostKeys, code)) return hostKeys[code];
    if (typeof code === 'string' && /^[a-z][a-z0-9_]*$/.test(code)) {
        try {
            window.AurvekI18n.render(`chat_errors.${code}`);
            return `chat_errors.${code}`;
        } catch (_) { /* Unknown codes have a safe product-facing fallback. */ }
    }
    return 'embed.error';
}

function embeddedErrorText(payload) {
    return window.AurvekI18n.t(embeddedErrorKey(payload));
}

function accessibleCopyControl(element) {
    window.AurvekI18n.bindAttribute(element, 'aria-label', 'chat.copy_text');
    element.tabIndex = 0;
    element.setAttribute('role', 'button');
    element.addEventListener('keydown', event => {
        if (event.key === 'Enter' || event.key === ' ') {
            event.preventDefault();
            element.click();
        }
    });
}

function memoryHealthShouldSurface(health) {
    if (!health || health.enabled === false) return false;
    if (health.should_surface === false) return false;
    return ['suspected', 'degraded', 'unavailable'].includes(health.status);
}

function memoryHealthFallbackMessage(health) {
    if (!health) return '';
    if (health.status === 'unavailable') {
        return window.AurvekI18n.t('chat.memory_unavailable');
    }
    return window.AurvekI18n.t('chat.memory_degraded');
}

function setCurrentMemoryHealth(health) {
    currentMemoryHealth = health || null;
    renderMemoryHealthBanner();
}

function renderMemoryHealthBanner() {
    const banner = document.getElementById('memory-health-banner');
    const textEl = document.getElementById('memory-health-banner-text');
    if (!banner || !textEl) return;

    if (!memoryHealthShouldSurface(currentMemoryHealth)) {
        banner.style.display = 'none';
        textEl.textContent = '';
        return;
    }

    textEl.textContent = memoryHealthFallbackMessage(currentMemoryHealth);
    banner.style.display = 'flex';
}

async function refreshMemoryHealthBanner() {
    if (window.AurvekEmbed) return;
    try {
        const response = await secureFetch('/api/user/memory-status', { method: 'GET' });
        if (!response || !response.ok) return;
        const data = await response.json();
        setCurrentMemoryHealth(data.memory_health || data.health || null);
    } catch (error) {
        console.debug('Memory health check failed:', error);
    }
}

// =============================================
// API Key Mode Manager
// =============================================
function getCurrentConversationLlmIdForUi() {
    const selectorLlmId = parseInt(window.modelSelector?.currentLlmId, 10);
    if (Number.isInteger(selectorLlmId) && selectorLlmId > 0) {
        return selectorLlmId;
    }
    const selected = window.selectedChat &&
        conversationIdsMatch(
            window.selectedChat.dataset?.conversationId,
            typeof currentConversationId !== 'undefined' ? currentConversationId : null
        )
        ? window.selectedChat
        : null;
    const selectedLlmId = parseInt(
        selected?.dataset?.llmId || selected?._conversationData?.llm_id,
        10
    );
    if (Number.isInteger(selectedLlmId) && selectedLlmId > 0) {
        return selectedLlmId;
    }
    const embedded = typeof embeddedInitialConversations !== 'undefined' &&
        Array.isArray(embeddedInitialConversations)
        ? embeddedInitialConversations.find(conversation =>
            conversationIdsMatch(
                conversation.id,
                typeof currentConversationId !== 'undefined'
                    ? currentConversationId
                    : null
            ))
        : null;
    const embeddedLlmId = parseInt(embedded?.llm_id, 10);
    return Number.isInteger(embeddedLlmId) && embeddedLlmId > 0
        ? embeddedLlmId
        : null;
}

function currentConversationUsesChatGptSubscription() {
    const llmId = getCurrentConversationLlmIdForUi();
    if (!llmId || typeof availableModels === 'undefined' ||
        !Array.isArray(availableModels)) {
        return false;
    }
    return availableModels.some(model =>
        Number(model.id) === llmId && model.machine === 'GPTSub'
    );
}

window.currentConversationUsesChatGptSubscription =
    currentConversationUsesChatGptSubscription;

const ApiKeyManager = {
    mode: 'both_prefer_own',
    canSend: false,
    requiresOwn: true,
    hasOwn: false,
    initialized: false,

    initializeFromPage() {
        if (this.initialized) return;
        this.mode = typeof globalThis.apiKeyMode !== 'undefined'
            ? globalThis.apiKeyMode
            : 'both_prefer_own';
        this.canSend = typeof globalThis.canSendMessages !== 'undefined'
            ? globalThis.canSendMessages === true
            : false;
        this.requiresOwn = typeof globalThis.requiresOwnKeys !== 'undefined'
            ? globalThis.requiresOwnKeys === true
            : true;
        this.hasOwn = typeof globalThis.hasOwnKeys !== 'undefined'
            ? globalThis.hasOwnKeys === true
            : false;
        this.initialized = true;
    },

    /**
     * Check if user can send messages based on API key configuration
     * @returns {boolean}
     */
    canSendMessages: function() {
        // chat.js loads before the template's inline page context. Hydrate on
        // first use (after DOMContentLoaded) instead of caching permissive
        // defaults while those globals are still undefined.
        this.initializeFromPage();
        return window.currentConversationApplicationFunding?.()?.sponsored === true ||
            this.canSend || currentConversationUsesChatGptSubscription();
    },

    /**
     * Update the API key status by fetching from server
     * @returns {Promise<void>}
     */
    async refreshStatus() {
        if (window.AurvekEmbed) return;
        try {
            const response = await fetch('/api/user/api-key-status');
            if (response.ok) {
                const data = await response.json();
                this.mode = data.mode;
                this.canSend = data.can_send_messages;
                this.requiresOwn = data.requires_own_keys;
                this.hasOwn = data.has_own_keys;
                this.initialized = true;

                // Update UI based on new status
                this.updateUI();
            }
        } catch (error) {
            console.error('Failed to refresh API key status:', error);
        }
    },

    /**
     * Update UI elements based on current API key status
     */
    updateUI() {
        const banner = document.getElementById('api-keys-required-banner');
        const inputContainer = document.getElementById('message-input-container');

        if (this.canSendMessages()) {
            // Hide banner and enable input
            if (banner) banner.style.display = 'none';
            if (inputContainer) inputContainer.removeAttribute('data-disabled');
        } else {
            // Show banner and disable input
            if (banner) banner.style.display = 'block';
            if (inputContainer) inputContainer.setAttribute('data-disabled', 'true');
        }
        if (typeof window.updateConversationBalanceAvailability === 'function') {
            window.updateConversationBalanceAvailability();
        }
    },

    /**
     * Handle API key error response from server
     * @param {Object} errorData - Error data from server
     */
    handleApiKeyError(errorData) {
        if (errorData.error === 'api_keys_required' || errorData.action === 'configure_api_keys') {
            if (window.AurvekEmbed) {
                NotificationModal.warning(() => window.AurvekI18n.t('chat.api_keys_title'),
                    () => window.AurvekI18n.t('embed.keys'));
                return;
            }
            NotificationModal.confirm(
                () => window.AurvekI18n.t('chat.api_keys_title'),
                () => window.AurvekI18n.t('chat.api_keys_confirm'),
                () => {
                    window.location.href = '/api-credentials';
                },
                null,
                { confirmText: window.AurvekI18n.t('chat.configure'), type: 'warning' }
            );
        }
    }
};

const COLLAPSIBLE_LINE_THRESHOLD = 11;

function applyCollapsibleUserMsg(divText, messageContent) {
    requestAnimationFrame(() => {
        const lineHeight = parseFloat(getComputedStyle(divText).lineHeight);
        const maxCollapsedHeight = lineHeight * COLLAPSIBLE_LINE_THRESHOLD;
        if (divText.scrollHeight > maxCollapsedHeight + lineHeight) {
            divText.classList.add('user-msg-collapsed');
            divText.style.setProperty('--collapsed-height', maxCollapsedHeight + 'px');

            const toggleBtn = document.createElement('button');
            toggleBtn.className = 'user-msg-toggle';
            window.AurvekI18n.bindText(toggleBtn, 'chat.more');
            toggleBtn.addEventListener('click', () => {
                const isCollapsed = divText.classList.toggle('user-msg-collapsed');
                window.AurvekI18n.bindText(toggleBtn, isCollapsed ? 'chat.more' : 'chat.less');
                if (isCollapsed) {
                    const msg = divText.closest('.message');
                    if (msg.getBoundingClientRect().top < 0) {
                        msg.scrollIntoView({ behavior: 'smooth', block: 'center' });
                    }
                }
            });
            messageContent.insertBefore(toggleBtn, divText.nextSibling);
        }
    });
}

function applyCollapsibleCodeBlocks(container) {
    requestAnimationFrame(() => {
        container.querySelectorAll('.code-block').forEach(block => {
            if (block.querySelector('.code-block-toggle')) return;
            const pre = block.querySelector('pre');
            if (!pre) return;
            const code = pre.querySelector('code');
            if (!code) return;
            const lineHeight = parseFloat(getComputedStyle(code).lineHeight);
            const maxCollapsedHeight = lineHeight * COLLAPSIBLE_LINE_THRESHOLD;
            if (pre.scrollHeight > maxCollapsedHeight + lineHeight) {
                pre.classList.add('code-block-collapsed');
                pre.style.setProperty('--collapsed-height', maxCollapsedHeight + 'px');

                const toggleBtn = document.createElement('button');
                toggleBtn.className = 'code-block-toggle';
                window.AurvekI18n.bindText(toggleBtn, 'chat.more');
                toggleBtn.addEventListener('click', () => {
                    const isCollapsed = pre.classList.toggle('code-block-collapsed');
                    window.AurvekI18n.bindText(toggleBtn, isCollapsed ? 'chat.more' : 'chat.less');
                    if (isCollapsed) {
                        const msg = block.closest('.message');
                        if (msg && msg.getBoundingClientRect().top < 0) {
                            msg.scrollIntoView({ behavior: 'smooth', block: 'center' });
                        }
                    }
                });
                block.appendChild(toggleBtn);
            }
        });
    });
}

function buildSourcesBlock(citations) {
    const list = document.createElement('div');
    list.className = 'sources-list';

    const seen = new Set();
    let count = 0;
    citations.forEach(function(c) {
        if (!c.url || seen.has(c.url) || !/^https?:\/\//i.test(c.url)) return;
        seen.add(c.url);
        count++;

        const item = document.createElement('a');
        item.className = 'source-item';
        item.href = c.url;
        item.target = '_blank';
        item.rel = 'noopener noreferrer';

        let domain = '';
        try { domain = new URL(c.url).hostname.replace('www.', ''); } catch(e) {}

        const favicon = document.createElement('img');
        favicon.className = 'source-favicon';
        favicon.src = 'https://www.google.com/s2/favicons?domain=' + encodeURIComponent(domain) + '&sz=16';
        favicon.alt = '';
        favicon.loading = 'lazy';
        favicon.onerror = function() { this.style.display = 'none'; };

        const info = document.createElement('div');
        info.className = 'source-info';

        const title = document.createElement('div');
        title.className = 'source-title';
        title.textContent = c.title || domain;

        const domainEl = document.createElement('div');
        domainEl.className = 'source-domain';
        domainEl.textContent = domain;

        info.appendChild(title);
        info.appendChild(domainEl);
        item.appendChild(favicon);
        item.appendChild(info);
        list.appendChild(item);
    });

    if (count === 0) return null;

    const block = document.createElement('div');
    block.className = 'sources-block';

    const header = document.createElement('div');
    header.className = 'sources-header';
    header.innerHTML = '<i class="fas fa-chevron-right sources-chevron"></i> ';
    const sourcesLabel = document.createElement('span');
    window.AurvekI18n.bindText(sourcesLabel, 'chat.sources', { count });
    header.appendChild(sourcesLabel);
    header.addEventListener('click', function() {
        block.classList.toggle('expanded');
    });

    block.appendChild(header);
    block.appendChild(list);
    return block;
}

function renderMarkdownIntoElement(targetElement, markdownText) {
    const text = typeof markdownText === 'string' ? markdownText : String(markdownText || '');
    let processedHTML = DOMPurify.sanitize(marked.parse(text));
    if (window.AurvekEmbed) {
        const template = document.createElement('template');
        template.innerHTML = processedHTML;
        template.content.querySelectorAll('img[src], video[src], source[src]').forEach(media => {
            const url = window.AurvekEmbed.resourceUrl(media.getAttribute('src'));
            if (url) media.setAttribute('src', url);
            else media.remove();
        });
        template.content.querySelectorAll('a[href]').forEach(link => {
            const url = window.AurvekEmbed.resourceUrl(link.getAttribute('href'));
            if (url) link.setAttribute('href', url);
        });
        processedHTML = template.innerHTML;
    }
    formatCodeBlocks(processedHTML, targetElement);

    targetElement.querySelectorAll('pre code').forEach((el) => {
        hljs.highlightElement(el);
    });

    const ownerMessage = typeof targetElement.closest === 'function' ? targetElement.closest('.message') : null;
    const refAnnotations = ownerMessage?._referencedAnnotations;
    if (refAnnotations && refAnnotations.length && window.AurvekAnnotations) {
        window.AurvekAnnotations.enhanceAssistantAnnotations(targetElement, refAnnotations);
    }
}

function getActiveMultiAiSlideText(messageElement) {
    if (!messageElement || typeof messageElement.querySelector !== 'function') {
        return '';
    }
    const carousel = messageElement.querySelector('.multi-ai-carousel');
    if (!carousel) return '';

    const api = carousel._multiAiApi;
    if (api && typeof api.getActiveText === 'function') {
        return api.getActiveText();
    }

    const activeContent = carousel.querySelector('.multi-ai-slide.active .multi-ai-slide-content');
    if (!activeContent) return '';
    const raw = window.AurvekAnnotations ? window.AurvekAnnotations.getCleanElementText(activeContent) : activeContent.textContent;
    return raw.trim();
}

function createMultiAiCarousel(models = []) {
    const normalizedModels = (Array.isArray(models) ? models : []).map((model, index) => {
        let llmId = Number.parseInt(model?.llm_id, 10);
        if (!Number.isFinite(llmId)) {
            llmId = -(index + 1);
        }

        return {
            llm_id: llmId,
            machine: model?.machine || window.AurvekI18n.t('chat.ai'),
            model: model?.model || window.AurvekI18n.t('chat.model_index', { index: index + 1 }),
        };
    });

    const carousel = document.createElement('div');
    carousel.classList.add('multi-ai-carousel');
    carousel.tabIndex = 0;

    const header = document.createElement('div');
    header.classList.add('multi-ai-header');

    const label = document.createElement('span');
    label.classList.add('multi-ai-label');
    window.AurvekI18n.bindText(label, 'chat.multi_compare');

    const nav = document.createElement('div');
    nav.classList.add('multi-ai-nav');

    const prevBtn = document.createElement('button');
    prevBtn.type = 'button';
    window.AurvekI18n.bindAttribute(prevBtn, 'aria-label', 'chat.previous_model');
    prevBtn.classList.add('multi-ai-nav-btn', 'multi-ai-prev');
    prevBtn.innerHTML = '<i class="fas fa-chevron-left"></i>';

    const indicator = document.createElement('div');
    indicator.classList.add('multi-ai-indicator');

    const nextBtn = document.createElement('button');
    nextBtn.type = 'button';
    window.AurvekI18n.bindAttribute(nextBtn, 'aria-label', 'chat.next_model');
    nextBtn.classList.add('multi-ai-nav-btn', 'multi-ai-next');
    nextBtn.innerHTML = '<i class="fas fa-chevron-right"></i>';

    nav.appendChild(prevBtn);
    nav.appendChild(indicator);
    nav.appendChild(nextBtn);
    header.appendChild(label);
    header.appendChild(nav);

    const slidesContainer = document.createElement('div');
    slidesContainer.classList.add('multi-ai-slides-container');

    carousel.appendChild(header);
    carousel.appendChild(slidesContainer);

    const slides = [];
    const textsByLlmId = new Map();
    let activeIndex = 0;
    let globalErrorEl = null;

    function getSlideState(llmId) {
        const normalized = Number.parseInt(llmId, 10);
        return slides.find((slide) => slide.llmId === normalized) || null;
    }

    function setActiveSlide(nextIndex) {
        if (!slides.length) return;
        if (nextIndex < 0 || nextIndex >= slides.length) return;

        activeIndex = nextIndex;
        slides.forEach((slide, idx) => {
            slide.element.classList.toggle('active', idx === activeIndex);
            slide.dot.classList.toggle('active', idx === activeIndex);
            slide.dot.setAttribute('aria-pressed', idx === activeIndex ? 'true' : 'false');
        });

        prevBtn.disabled = activeIndex === 0;
        nextBtn.disabled = activeIndex === slides.length - 1;
    }

    function setSlideContent(llmId, content, append = false) {
        const slide = getSlideState(llmId);
        if (!slide) return false;

        const current = textsByLlmId.get(slide.llmId) || '';
        const newValue = append ? `${current}${content || ''}` : String(content || '');
        textsByLlmId.set(slide.llmId, newValue);

        renderMarkdownIntoElement(slide.paragraph, newValue);
        slide.element.classList.remove('error');
        applyCollapsibleCodeBlocks(slide.element);
        initializeNewImages(slide.element);
        return true;
    }

    function setSlideError(llmId, errorText) {
        const slide = getSlideState(llmId);
        if (!slide) return false;

        const text = String(errorText || window.AurvekI18n.t('chat.unknown_error'));
        textsByLlmId.set(slide.llmId, text);
        slide.paragraph.innerHTML = '';
        const errorSpan = document.createElement('span');
        errorSpan.classList.add('multi-ai-slide-error');
        errorSpan.textContent = text;
        slide.paragraph.appendChild(errorSpan);
        slide.element.classList.add('error', 'completed');
        return true;
    }

    function markSlideDone(llmId) {
        const slide = getSlideState(llmId);
        if (!slide) return false;
        slide.element.classList.add('completed');
        return true;
    }

    function setGlobalError(errorText) {
        const text = String(errorText || window.AurvekI18n.t('chat.unexpected_error'));
        if (!globalErrorEl) {
            globalErrorEl = document.createElement('div');
            globalErrorEl.classList.add('multi-ai-global-error');
            carousel.insertBefore(globalErrorEl, slidesContainer);
        }
        globalErrorEl.textContent = text;
    }

    function getActiveText() {
        if (!slides.length) return '';
        const activeSlide = slides[activeIndex];
        if (!activeSlide) return '';
        const rawMarkdown = textsByLlmId.get(activeSlide.llmId);
        if (typeof rawMarkdown === 'string' && rawMarkdown.trim()) {
            return rawMarkdown.trim();
        }
        if (!activeSlide.content || typeof activeSlide.content.textContent !== 'string') {
            return '';
        }
        const raw = window.AurvekAnnotations ? window.AurvekAnnotations.getCleanElementText(activeSlide.content) : activeSlide.content.textContent;
        return raw.trim();
    }

    function setActiveSlideByLlmId(llmId) {
        const normalized = Number.parseInt(llmId, 10);
        const idx = slides.findIndex((slide) => slide.llmId === normalized);
        if (idx >= 0) {
            setActiveSlide(idx);
            return true;
        }
        return false;
    }

    normalizedModels.forEach((model, index) => {
        const slide = document.createElement('div');
        slide.classList.add('multi-ai-slide');
        slide.dataset.llmId = String(model.llm_id);

        const slideHeader = document.createElement('div');
        slideHeader.classList.add('multi-ai-slide-header');

        const modelName = document.createElement('span');
        modelName.classList.add('multi-ai-model-name');
        modelName.textContent = model.model;

        const providerTag = document.createElement('span');
        providerTag.classList.add('multi-ai-provider-tag');
        providerTag.textContent = model.machine;

        const content = document.createElement('div');
        content.classList.add('multi-ai-slide-content');
        const paragraph = document.createElement('p');
        content.appendChild(paragraph);

        slideHeader.appendChild(modelName);
        slideHeader.appendChild(providerTag);
        slide.appendChild(slideHeader);
        slide.appendChild(content);
        slidesContainer.appendChild(slide);

        const dot = document.createElement('button');
        dot.type = 'button';
        dot.classList.add('multi-ai-dot');
        window.AurvekI18n.bindAttribute(dot, 'aria-label', 'chat.view_model', { model: model.model });
        dot.addEventListener('click', () => setActiveSlide(index));
        indicator.appendChild(dot);

        slides.push({
            llmId: model.llm_id,
            element: slide,
            content,
            paragraph,
            dot,
        });
    });

    prevBtn.addEventListener('click', () => setActiveSlide(activeIndex - 1));
    nextBtn.addEventListener('click', () => setActiveSlide(activeIndex + 1));
    carousel.addEventListener('keydown', (event) => {
        if (event.key === 'ArrowLeft') {
            event.preventDefault();
            setActiveSlide(activeIndex - 1);
        } else if (event.key === 'ArrowRight') {
            event.preventDefault();
            setActiveSlide(activeIndex + 1);
        }
    });

    if (slides.length > 0) {
        setActiveSlide(0);
    } else {
        prevBtn.disabled = true;
        nextBtn.disabled = true;
    }

    carousel._multiAiApi = {
        setSlideContent,
        appendChunk: (llmId, chunk) => setSlideContent(llmId, chunk, true),
        setSlideError,
        markSlideDone,
        setActiveSlideByLlmId,
        setGlobalError,
        setActiveByLlmId: (llmId) => {
            const target = getSlideState(llmId);
            if (!target) return false;
            const idx = slides.findIndex((slide) => slide.llmId === target.llmId);
            if (idx >= 0) setActiveSlide(idx);
            return idx >= 0;
        },
        getActiveText,
    };

    return carousel;
}

function normalizeMessageChannelProvenance(messageObj) {
    const provenance = messageObj?.channel_provenance;
    if (!provenance || typeof provenance !== 'object') return null;

    const channel = String(provenance.channel || '').trim().toLowerCase();
    if (channel !== 'whatsapp' && channel !== 'telegram') return null;

    const direction = String(provenance.direction || '').trim().toLowerCase();
    const contentKind = String(provenance.content_kind || '').trim().toLowerCase();
    const voiceNote = provenance.voice_note && typeof provenance.voice_note === 'object'
        ? provenance.voice_note
        : null;
    const audio = voiceNote?.audio && typeof voiceNote.audio === 'object'
        ? voiceNote.audio
        : null;
    const audioUrl = audio?.available === true && typeof audio.url === 'string'
        ? audio.url.trim()
        : '';
    const contentLabelKey = contentKind === 'audio' ? 'chat.audio'
        : (contentKind === 'voice_reply' ? 'chat.voice_reply'
            : (contentKind === 'voice_note' || voiceNote ? 'chat.voice_note' : null));
    const contentLabel = contentLabelKey ? window.AurvekI18n.t(contentLabelKey) : '';

    return {
        channel,
        direction,
        contentKind,
        contentLabel,
        contentLabelKey,
        originalAudio: audioUrl ? {
            url: audioUrl,
            label: contentLabel || window.AurvekI18n.t('chat.audio'),
        } : null,
    };
}

function createMessageChannelBadge(provenance) {
    if (!provenance) return null;

    const channelLabel = provenance.channel === 'whatsapp' ? 'WhatsApp' : 'Telegram';
    const badge = document.createElement('span');
    badge.classList.add(
        'message-channel-provenance',
        `message-channel-provenance-${provenance.channel}`
    );

    const description = () => {
        const key = provenance.direction === 'inbound' ? 'chat.channel_received'
            : (provenance.direction === 'outbound' ? 'chat.channel_reply' : 'chat.channel_message');
        const base = window.AurvekI18n.t(key, { channel: channelLabel });
        return provenance.contentLabelKey ? window.AurvekI18n.t('chat.channel_content', {
            description: base, kind: window.AurvekI18n.t(provenance.contentLabelKey),
        }) : base;
    };
    window.AurvekI18n.bindValue(badge, description, 'title');
    window.AurvekI18n.bindValue(badge, description, 'aria-label');

    const channelIcon = document.createElement('i');
    getExternalPlatformIcon(provenance.channel).split(/\s+/).forEach(className => {
        if (className) channelIcon.classList.add(className);
    });
    channelIcon.setAttribute('aria-hidden', 'true');

    const channelName = document.createElement('span');
    channelName.className = 'message-channel-name';
    channelName.textContent = channelLabel;
    badge.append(channelIcon, channelName);

    if (provenance.contentLabel) {
        const kind = document.createElement('span');
        kind.className = 'message-channel-kind';
        const kindIcon = document.createElement('i');
        kindIcon.className = provenance.contentKind === 'audio'
            ? 'fas fa-file-audio'
            : (provenance.contentKind === 'voice_reply'
                ? 'fas fa-volume-high'
                : 'fas fa-microphone');
        kindIcon.setAttribute('aria-hidden', 'true');
        const kindLabel = document.createElement('span');
        window.AurvekI18n.bindText(kindLabel, provenance.contentLabelKey);
        kind.append(kindIcon, kindLabel);
        badge.appendChild(kind);
    }

    return badge;
}

function getVoiceInterruptionPresentation(author, messageObj) {
    const phone = messageObj?.phone_provenance;
    const elevenLabsVoice = messageObj?.elevenlabs_voice;
    const metadata = phone?.interrupted === true
        ? phone
        : (elevenLabsVoice?.interrupted === true ? elevenLabsVoice : null);
    if (!metadata) return null;

    const participant = String(metadata.participant || '').trim().toLowerCase();
    const isAssistant = participant === 'assistant' || (!participant && author !== 'user');
    return {
        appendEllipsis: isAssistant,
        label: isAssistant ? window.AurvekI18n.t('chat.interrupted') : window.AurvekI18n.t('chat.response_interrupted'),
        source: metadata === phone ? 'phone' : 'voice'
    };
}

function shouldAppendInterruptionEllipsis(text) {
    const normalized = String(text || '').trimEnd();
    return normalized.length > 0 && !/(?:\u2026|\.{3})$/.test(normalized);
}

function appendInterruptionEllipsis(container, text) {
    if (!container || !shouldAppendInterruptionEllipsis(text)) return;

    let target = container;
    const lastBlock = container.lastElementChild;
    if (lastBlock) {
        const tagName = String(lastBlock.tagName || '').toLowerCase();
        if (tagName === 'p' || tagName === 'blockquote') {
            target = lastBlock;
        } else if (tagName === 'ul' || tagName === 'ol') {
            target = lastBlock.lastElementChild;
        } else {
            // Do not imply that a code block or attachment was truncated.
            return;
        }
    }
    if (!target) return;

    const ellipsis = document.createElement('span');
    ellipsis.className = 'message-interruption-ellipsis';
    ellipsis.textContent = ' \u2026';
    ellipsis.setAttribute('aria-hidden', 'true');
    target.appendChild(ellipsis);
}

function addMessage(author, message, timestampInfo = null, isTemporary = false, messageObj = null, prepend = false, container = null, messageId = null, citations = null) {
    var divMessage = document.createElement('div');
    divMessage.classList.add('message', 'text-white', author === 'user' ? 'user' : 'bot');
    if (messageId) {
        divMessage.dataset.messageId = messageId;
    }
    if (author === 'bot' && Array.isArray(messageObj?.referenced_annotations) && messageObj.referenced_annotations.length > 0) {
        divMessage._referencedAnnotations = messageObj.referenced_annotations;
    }

    var messageContentContainer = document.createElement('div');
    messageContentContainer.classList.add('message-content-container');

    var avatarContainer = createAvatar(author);
    messageContentContainer.appendChild(avatarContainer);

    var messageContent = document.createElement('div');
    messageContent.classList.add('message-content');

    const phoneProvenance = messageObj?.phone_provenance;
    if (phoneProvenance?.phone_call_id) {
        divMessage.dataset.phoneCallId = String(phoneProvenance.phone_call_id);
        const phoneBadge = document.createElement('button');
        phoneBadge.type = 'button';
        phoneBadge.className = 'message-phone-provenance';
        window.AurvekI18n.bindAttribute(phoneBadge, 'aria-label', 'chat.phone_details');
        window.AurvekI18n.bindAttribute(phoneBadge, 'title', 'chat.phone_details');
        const phoneIcon = document.createElement('i');
        phoneIcon.className = 'fas fa-phone';
        phoneIcon.setAttribute('aria-hidden', 'true');
        const phoneLabel = document.createElement('span');
        window.AurvekI18n.bindText(phoneLabel, 'chat.phone');
        phoneBadge.append(phoneIcon, phoneLabel);
        phoneBadge.addEventListener('click', () => {
            window.AurvekPhoneHistory?.showCall(String(phoneProvenance.phone_call_id));
        });
        messageContent.appendChild(phoneBadge);
    }

    const channelProvenance = normalizeMessageChannelProvenance(messageObj);
    const channelBadge = createMessageChannelBadge(channelProvenance);
    if (channelBadge) {
        divMessage.dataset.messageChannel = channelProvenance.channel;
        if (channelProvenance.contentKind) {
            divMessage.dataset.messageContentKind = channelProvenance.contentKind;
        }
        messageContent.appendChild(channelBadge);
    }

    const interruptionPresentation = getVoiceInterruptionPresentation(author, messageObj);
    if (interruptionPresentation) {
        divMessage.dataset.messageInterrupted = 'true';
        const interruptionBadge = document.createElement('span');
        interruptionBadge.className = [
            'message-interruption-state',
            `message-interruption-state-${interruptionPresentation.source}`
        ].join(' ');
        window.AurvekI18n.bindText(interruptionBadge, interruptionPresentation.appendEllipsis
            ? 'chat.interrupted' : 'chat.response_interrupted');
        window.AurvekI18n.bindAttribute(interruptionBadge, 'title', interruptionPresentation.appendEllipsis
            ? 'chat.interrupted_verified' : 'chat.interrupted_no_text');
        messageContent.appendChild(interruptionBadge);
    }

    if (isTemporary) {
        divMessage.classList.add('temporary-message');
    }

    let messageText = '';

    if (messageObj) {
        if (messageObj.type === 'text') {
            messageText = messageObj.text;
            const hasUserAnnotationsOnly = (
                author === 'user' &&
                !String(messageText || '').trim() &&
                Array.isArray(messageObj.annotations) &&
                messageObj.annotations.length > 0
            );
            if (!hasUserAnnotationsOnly) {
                var divText = document.createElement('p');
                if (author === 'user') {
                    divText.classList.add('preserve-whitespace');
                    divText.textContent = messageText;
                } else {
                    renderMarkdownIntoElement(divText, messageText);
                }
                if (interruptionPresentation?.appendEllipsis) {
                    appendInterruptionEllipsis(divText, messageText);
                }
                messageContent.appendChild(divText);
                if (author === 'user') applyCollapsibleUserMsg(divText, messageContent);
                else applyCollapsibleCodeBlocks(divText);
            }
        } else if (messageObj.type === 'multi_ai' && author === 'bot') {
            const rawResponses = Array.isArray(messageObj.responses) ? messageObj.responses : [];
            const normalizedResponses = rawResponses.map((response, index) => {
                let llmId = Number.parseInt(response?.llm_id, 10);
                if (!Number.isFinite(llmId)) {
                    llmId = -(index + 1);
                }
                return {
                    llm_id: llmId,
                    machine: response?.machine || window.AurvekI18n.t('chat.ai'),
                    model: response?.model || `Model ${index + 1}`,
                    content: String(response?.content || ''),
                    error: Boolean(response?.error),
                };
            });

            const carousel = createMultiAiCarousel(normalizedResponses);
            divMessage.classList.add('multi-ai-message');
            divMessage._multiAiCarousel = carousel;
            messageContent.appendChild(carousel);

            if (carousel._multiAiApi) {
                normalizedResponses.forEach((response) => {
                    if (response.error) {
                        carousel._multiAiApi.setSlideError(response.llm_id, response.content);
                    } else {
                        carousel._multiAiApi.setSlideContent(response.llm_id, response.content);
                    }
                    carousel._multiAiApi.markSlideDone(response.llm_id);
                });
            }

            messageText = normalizedResponses.find((r) => !r.error)?.content || normalizedResponses[0]?.content || '';
        } else if (messageObj.type === 'image_url') {
            var imgElement = document.createElement('img');
            imgElement.src = window.AurvekEmbed ? window.AurvekEmbed.resourceUrl(messageObj.url) : messageObj.url;
            imgElement.alt = messageObj.alt || '';
            imgElement.loading = 'lazy';
            imgElement.style.maxWidth = '256px';
            imgElement.style.maxHeight = '256px';
            imgElement.style.objectFit = 'contain';
            imgElement.style.cursor = 'pointer';
            imgElement.dataset.fullsize = messageObj.fullsize_url || messageObj.url.replace('_256.webp', '_fullsize.webp');
            imgElement.dataset.messageId = messageId;
            imgElement.dataset.attachmentRef = messageObj.attachment_ref || '';
            imgElement.onclick = function() {
                imageHandler.showFullsize(this.dataset.fullsize, this.dataset.messageId, this.dataset.attachmentRef);
            };
            messageContent.appendChild(imgElement);
        } else if (messageObj.type === 'video_url') {
            var videoElement = document.createElement('video');
            videoElement.src = window.AurvekEmbed ? window.AurvekEmbed.resourceUrl(messageObj.url) : messageObj.url;
            videoElement.controls = true;
            videoElement.style.maxWidth = '100%';
            videoElement.style.maxHeight = '480px';
            videoElement.style.width = 'auto';
            videoElement.style.height = 'auto';
            videoElement.preload = 'metadata';
            
            // Add poster image if available
            if (messageObj.poster) {
                videoElement.poster = window.AurvekEmbed ? window.AurvekEmbed.resourceUrl(messageObj.poster) : messageObj.poster;
            }
            
            // Add accessibility attributes
            if (messageObj.alt) {
                videoElement.setAttribute('aria-label', messageObj.alt);
                videoElement.title = messageObj.alt;
            }
            
            messageContent.appendChild(videoElement);
        } else if (messageObj.type === 'document_url') {
            var pdfEl = document.createElement('a');
            pdfEl.href = window.AurvekEmbed ? window.AurvekEmbed.resourceUrl(messageObj.url) : messageObj.url;
            pdfEl.target = '_blank';
            pdfEl.rel = 'noopener noreferrer';
            pdfEl.className = 'chat-pdf-attachment';
            var badge = document.createElement('span');
            badge.className = 'pdf-badge';
            badge.textContent = 'PDF';
            var label = document.createElement('span');
            window.AurvekI18n.bindText(label, 'chat.pdf_pages', { filename: messageObj.filename, count: Number(messageObj.pages) });
            pdfEl.appendChild(badge);
            pdfEl.appendChild(label);
            messageContent.appendChild(pdfEl);
        } else if (messageObj && messageObj.type === 'text_file') {
            var textAttachment = document.createElement(messageObj.url ? 'a' : 'div');
            if (messageObj.url) {
                textAttachment.href = window.AurvekEmbed ? window.AurvekEmbed.resourceUrl(messageObj.url) : messageObj.url;
                textAttachment.target = '_blank';
                textAttachment.rel = 'noopener noreferrer';
            }
            textAttachment.className = 'chat-text-attachment';
            var badge = document.createElement('span');
            badge.className = 'text-badge';
            badge.textContent = 'TXT';
            var label = document.createElement('span');
            window.AurvekI18n.bindText(label, 'chat.text_lines', { filename: messageObj.filename, count: Number(messageObj.lines) });
            textAttachment.appendChild(badge);
            textAttachment.appendChild(label);
            messageContent.appendChild(textAttachment);
        }
        if (window.AurvekEmbed?.config.application && messageObj.attachment_ref &&
                ['document_url', 'text_file'].includes(messageObj.type)) {
            const remove = document.createElement('button');
            remove.type = 'button';
            remove.className = 'btn btn-sm btn-outline-secondary ms-2';
            window.AurvekI18n.bindText(remove, 'chat.delete');
            remove.onclick = () => deleteApplicationAttachment(messageObj.attachment_ref);
            messageContent.appendChild(remove);
        }
    } else {
        messageText = String(message);
        var divText = document.createElement('p');
        if (author === 'user') {
            divText.classList.add('preserve-whitespace');
            divText.textContent = messageText;
        } else {
            renderMarkdownIntoElement(divText, messageText);
        }
        messageContent.appendChild(divText);
        if (author === 'user') applyCollapsibleUserMsg(divText, messageContent);
        else applyCollapsibleCodeBlocks(divText);
    }

    if (timestampInfo) {
    
        var infoContainer = document.createElement('div');
        infoContainer.classList.add('message-info');
    
        var iconContainer = document.createElement('div');
        iconContainer.classList.add('icon-container');
    
        const audioIcon = document.createElement('i');
        audioIcon.classList.add('fa', 'fa-volume-up', 'message-audio-action');
        audioIcon.dataset.baseIcon = 'fa-volume-up';
        audioIcon.style.cursor = 'pointer';
        audioIcon.style.display = 'inline';
        const retainedPhoneAudio = phoneProvenance?.audio &&
            typeof phoneProvenance.audio === 'object' &&
            phoneProvenance.audio.available === true &&
            typeof phoneProvenance.audio.url === 'string' &&
            phoneProvenance.audio.url.trim()
            ? {
                url: phoneProvenance.audio.url.trim(),
                label: window.AurvekI18n.t('chat.audio')
            }
            : null;
        const originalAudio = messageObj?.original_audio_url
            ? {url: messageObj.original_audio_url, label: messageObj.original_audio_label || window.AurvekI18n.t('chat.audio')}
            : retainedPhoneAudio || channelProvenance?.originalAudio || null;
        const audioActionLabel = originalAudio
            ? window.AurvekI18n.t('chat.play_original')
            : window.AurvekI18n.t('chat.read_aloud');
        const audioActionKey = originalAudio ? 'chat.play_original' : 'chat.read_aloud';
        window.AurvekI18n.bindAttribute(audioIcon, 'title', audioActionKey);
        window.AurvekI18n.bindAttribute(audioIcon, 'aria-label', audioActionKey);
        audioIcon.setAttribute('aria-pressed', 'false');
        audioIcon.setAttribute('role', 'button');
        audioIcon.tabIndex = 0;
        audioIcon.dataset.audioSource = originalAudio ? 'original' : 'tts';
        audioIcon.dataset.playLabel = audioActionLabel;
        window.AurvekI18n.bindAttribute(audioIcon, 'data-play-label', audioActionKey);

        const resolveMessageText = () => {
            let rawText = messageText;
            if (divMessage.classList.contains('multi-ai-message')) {
                const activeText = getActiveMultiAiSlideText(divMessage);
                if (activeText) rawText = activeText;
            }
            if (author === 'bot' && divMessage._referencedAnnotations?.length && window.AurvekAnnotations) {
                return window.AurvekAnnotations.formatTextForCopyOrTts(rawText, divMessage._referencedAnnotations);
            }
            if (author === 'user' && messageObj?.annotations?.length && window.AurvekAnnotations) {
                return window.AurvekAnnotations.formatUserAnnotationsForCopyOrTts(rawText, messageObj.annotations);
            }
            return rawText;
        };

        audioIcon.dataset.id = currentConversationId;
        const activateAudio = function() {
            if (originalAudio) {
                playOriginalAudio(originalAudio.url, audioIcon, originalAudio.label);
                return;
            }
            textToSpeech(resolveMessageText(), user_id, currentConversationId, audioIcon, author);
        };
        audioIcon.onclick = activateAudio;
        audioIcon.onkeydown = function(event) {
            if (event.key === 'Enter' || event.key === ' ') {
                event.preventDefault();
                activateAudio();
            }
        };

        const bookmarkIcon = document.createElement('i');
        bookmarkIcon.classList.add('fas', 'fa-bookmark', 'bookmark-icon');
        bookmarkIcon.style.cursor = 'pointer';
        bookmarkIcon.style.display = 'none';
        window.AurvekI18n.bindAttribute(bookmarkIcon, 'title', 'chat.bookmark_add');

        if (messageObj && messageObj.is_bookmarked) {
            bookmarkIcon.classList.add('bookmarked');
            bookmarkIcon.style.display = 'inline';
        }
    
        const conversationId = messageObj && messageObj.conversation_id ? messageObj.conversation_id : currentConversationId;
        bookmarkIcon.dataset.bookmarkConversationId = conversationId;
    
        bookmarkIcon.onclick = function() {
            const messageElement = this.closest('.message');
            const resolvedMessageId = messageElement ? messageElement.dataset.messageId : null;
            if (resolvedMessageId) {
                toggleBookmark(resolvedMessageId, currentConversationId, this);
            } else {
                console.error('Could not find message ID to mark as favorite');
            }
        };

        let retranscriptionIcon = null;
        const canRetranscribeVoiceNote = Boolean(
            messageObj?.type === 'text' &&
            messageId !== null &&
            messageId !== undefined &&
            channelProvenance?.direction === 'inbound' &&
            channelProvenance?.contentKind === 'voice_note' &&
            channelProvenance?.originalAudio
        );
        if (canRetranscribeVoiceNote) {
            retranscriptionIcon = document.createElement('i');
            retranscriptionIcon.classList.add(
                'fas',
                'fa-sync-alt',
                'voice-note-retranscription-action'
            );
            retranscriptionIcon.dataset.messageId = String(messageId);
            window.AurvekI18n.bindAttribute(retranscriptionIcon, 'title', 'chat.retranscribe');
            window.AurvekI18n.bindAttribute(retranscriptionIcon, 'aria-label', 'chat.retranscribe');
            retranscriptionIcon.setAttribute('role', 'button');
            retranscriptionIcon.tabIndex = 0;
            const openRetranscription = () => {
                window.AurvekVoiceNoteRetranscription?.open(messageId);
            };
            retranscriptionIcon.addEventListener('click', openRetranscription);
            retranscriptionIcon.addEventListener('keydown', event => {
                if (event.key === 'Enter' || event.key === ' ') {
                    event.preventDefault();
                    openRetranscription();
                }
            });
        }
    
        const copyIcon = document.createElement('i');
        copyIcon.classList.add('fas', 'fa-copy', 'copy-icon');
        copyIcon.style.cursor = 'pointer';
        copyIcon.style.display = 'none';
        window.AurvekI18n.bindAttribute(copyIcon, 'title', 'chat.copy_text');
        accessibleCopyControl(copyIcon);
        copyIcon.onclick = function() {
            copyToClipboard(resolveMessageText(), copyIcon);
        };
    
        iconContainer.appendChild(audioIcon);
        if (originalAudio) {
            const downloadIcon = document.createElement('i');
            downloadIcon.classList.add('fas', 'fa-download', 'message-audio-download');
            downloadIcon.style.cursor = 'pointer';
            downloadIcon.style.display = 'inline';
            window.AurvekI18n.bindAttribute(downloadIcon, 'title', 'chat.download_audio');
            window.AurvekI18n.bindAttribute(downloadIcon, 'aria-label', 'chat.download_audio');
            downloadIcon.setAttribute('role', 'button');
            downloadIcon.tabIndex = 0;
            downloadIcon.onclick = () => downloadOriginalAudio(originalAudio.url, messageId);
            downloadIcon.onkeydown = event => {
                if (event.key === 'Enter' || event.key === ' ') {
                    event.preventDefault();
                    downloadIcon.click();
                }
            };
            iconContainer.appendChild(downloadIcon);
        }
        if (retranscriptionIcon) iconContainer.appendChild(retranscriptionIcon);
        iconContainer.appendChild(bookmarkIcon);

        const isScratchpadMode = Boolean(window.AurvekScratchpad && window.AurvekScratchpad.isActive());

        if (author === 'bot' && !isScratchpadMode) {
            const rollbackIcon = document.createElement('i');
            rollbackIcon.classList.add('fas', 'fa-level-up-alt', 'rollback-icon');
            rollbackIcon.style.cursor = 'pointer';
            rollbackIcon.style.display = 'none';
            window.AurvekI18n.bindAttribute(rollbackIcon, 'title', 'chat.rollback_here');
            if (messageId) {
                rollbackIcon.setAttribute('data-message-id', messageId);
            }
            rollbackIcon.onclick = function() {
                rollbackConversation(this.getAttribute('data-message-id'), currentConversationId);
            };

            if (!isMyBookmarksView()) {
                iconContainer.appendChild(rollbackIcon);
            }
        }

        iconContainer.appendChild(copyIcon);

        // Branch icon - appears on all messages (user and bot), hidden in Bookmarks view and Scratchpad
        if (!isMyBookmarksView() && !isScratchpadMode) {
            const branchIcon = document.createElement('i');
            branchIcon.classList.add('fas', 'fa-code-branch', 'branch-icon');
            branchIcon.style.cursor = 'pointer';
            branchIcon.style.display = 'none';
            window.AurvekI18n.bindAttribute(branchIcon, 'title', 'chat.branch_here');
            if (messageId) {
                branchIcon.setAttribute('data-message-id', messageId);
            }
            branchIcon.onclick = function() {
                branchConversation(this.getAttribute('data-message-id'), currentConversationId);
            };
            iconContainer.appendChild(branchIcon);
        }

        // Scratchpad per-message reply-to-thread shortcut
        if (isScratchpadMode && !isMyBookmarksView()) {
            const replyThreadIcon = document.createElement('i');
            replyThreadIcon.classList.add('fas', 'fa-reply', 'scratchpad-reply-icon');
            replyThreadIcon.style.cursor = 'pointer';
            replyThreadIcon.style.display = 'none';
            window.AurvekI18n.bindAttribute(replyThreadIcon, 'title', 'chat_ui.scratchpad.reply_thread');
            replyThreadIcon.onclick = function() {
                const threadEl = this.closest('.scratchpad-thread');
                const tid = threadEl ? threadEl.dataset.threadId : null;
                if (tid && window.AurvekScratchpad) {
                    window.AurvekScratchpad.anchorThread(tid, { focusComposer: true });
                }
            };
            iconContainer.appendChild(replyThreadIcon);
        }

        // Add arrow icon in bookmarks view
        if (isMyBookmarksView() && conversationId) {
            const goToConversationIcon = document.createElement('i');
            goToConversationIcon.classList.add('fas', 'fa-arrow-right', 'go-to-conversation-icon');
            goToConversationIcon.style.cursor = 'pointer';
            goToConversationIcon.style.display = 'inline';
            window.AurvekI18n.bindAttribute(goToConversationIcon, 'title', 'chat.go_conversation');

            goToConversationIcon.onclick = function() {
                if (messageObj?.is_scratchpad && window.AurvekScratchpad && typeof window.AurvekScratchpad.open === 'function') {
                    window.AurvekScratchpad.open({ aroundMessageId: messageId });
                } else {
                    continueConversation(conversationId, window.AurvekI18n.t('chat.chat_id', { id: conversationId }), 'machine', false, messageId);
                }
            };

            iconContainer.appendChild(goToConversationIcon);
        }
    
        var timeSpan = document.createElement('span');
    
        // Determine the correct date based on whether it's a new or loaded message
        var messageDate;
        if (timestampInfo.isNewMessage) {
            messageDate = new Date(timestampInfo.timestamp.originalUtc);
        } else {
            // Assume timestampInfo is directly the date string from database
            if (typeof timestampInfo.timestamp.originalUtc === 'string') {
                const timestamp = timestampInfo.timestamp.originalUtc.replace(' ', 'T');
                messageDate = new Date(/[zZ]$|[+-]\d{2}:?\d{2}$/.test(timestamp) ? timestamp : timestamp + 'Z');
            } else {
                console.error('timestampInfo.timestamp.originalUtc is not a string:', timestampInfo.timestamp.originalUtc);
                window.AurvekI18n.bindText(timeSpan, 'chat.invalid_date');
            }
        }


        // Verify if date is valid
        if (!messageDate || isNaN(messageDate.getTime())) {
            console.error('Invalid date:', timestampInfo);
            window.AurvekI18n.bindText(timeSpan, 'chat.invalid_date');
        } else {
            // Convert UTC to local time
            var localDate = messageDate;
    
            // Format the time in the user's local time zone
            window.AurvekI18n.bindValue(timeSpan, () => localDate.toLocaleTimeString(window.AurvekI18n.locale, {
                hour: '2-digit', minute: '2-digit', hour12: false
            }));
    
            // Format full date for title
            window.AurvekI18n.bindValue(timeSpan, () => localDate.toLocaleString(window.AurvekI18n.locale, {
                year: 'numeric', month: '2-digit', day: '2-digit',
                hour: '2-digit', minute: '2-digit', hour12: false
            }), 'title');
    
        }
    
        infoContainer.appendChild(iconContainer);
        infoContainer.appendChild(timeSpan);

        // Render citations block for historical messages
        if (citations && citations.length > 0) {
            const sourcesBlock = buildSourcesBlock(citations);
            if (sourcesBlock) messageContent.appendChild(sourcesBlock);
        }

        messageContent.appendChild(infoContainer);
    }

    messageContentContainer.appendChild(messageContent);
    divMessage.appendChild(messageContentContainer);

    if (author === 'user' && Array.isArray(messageObj?.annotations) && messageObj.annotations.length > 0) {
        window.AurvekAnnotations?.renderMessageAnnotationsHeader?.(divMessage, messageObj.annotations);
    } else if (author === 'bot' && Array.isArray(divMessage._referencedAnnotations) && divMessage._referencedAnnotations.length > 0 && window.AurvekAnnotations) {
        if (divMessage.classList.contains('multi-ai-message')) {
            divMessage.querySelectorAll('.multi-ai-slide-content').forEach((slideEl) => {
                window.AurvekAnnotations.enhanceAssistantAnnotations(slideEl, divMessage._referencedAnnotations);
            });
        } else {
            window.AurvekAnnotations.enhanceAssistantAnnotations(messageContent, divMessage._referencedAnnotations);
        }
    }

    if (container) {
        container.appendChild(divMessage);
    } else {
        var chatMessagesContainer = document.getElementById('chat-messages-container');
        if (prepend) {
            chatMessagesContainer.insertBefore(divMessage, chatMessagesContainer.firstChild);
        } else {
            chatMessagesContainer.appendChild(divMessage);
            scrollToBottomIfNeeded();
        }
    }

    divMessage.addEventListener('mouseover', function() {
        const messageId = this.dataset.messageId;
        this.querySelectorAll('.fa-bookmark, .fa-copy, .fa-code-branch, .fa-level-up-alt, .fa-arrow-right, .fa-reply').forEach(icon => {
            if (!icon.classList.contains('bookmarked')) {
                if (icon.classList.contains('fa-bookmark') && !messageId) {
                    icon.style.display = 'none';
                    return;
                }
                icon.style.display = 'inline';
            }
        });
    });

    divMessage.addEventListener('mouseout', function() {
        this.querySelectorAll('.fa-bookmark, .fa-copy, .fa-code-branch, .fa-level-up-alt, .fa-arrow-right, .fa-reply').forEach(icon => {
            if (!icon.classList.contains('bookmarked')) {
                icon.style.display = 'none';
            }
        });
    });
    initializeNewImages(divMessage);

    return divMessage;
}

function rollbackConversation(messageId, conversationId) {
    if (!messageId) {
        console.error('No messageId provided for rollback');
        return;
    }
    NotificationModal.confirm(
        () => window.AurvekI18n.t('chat.rollback_title'),
        () => window.AurvekI18n.t('chat.rollback_confirm'),
        () => {
            fetch(`/api/conversations/${conversationId}/rollback`, {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                },
                body: JSON.stringify({ message_id: messageId })
            })
            .then(response => response.json())
            .then(data => {
                if (data.success) {
                    const chatMessagesContainer = document.getElementById('chat-messages-container');
                    const messages = Array.from(chatMessagesContainer.querySelectorAll('.message'));
                    let foundIndex = -1;

                    if (messageId) {
                        foundIndex = messages.findIndex(msg =>
                            msg.dataset.messageId === messageId ||
                            msg.querySelector(`[data-message-id="${messageId}"]`)
                        );
                    }

                    if (foundIndex !== -1) {
                        window.AurvekAnnotations?.clearPending?.();
                        for (let i = messages.length - 1; i > foundIndex; i--) {
                            messages[i].remove();
                        }
                        // Point cursor to the oldest message still in DOM (index 0),
                        // not the rollback target, to avoid re-fetching messages above it
                        const oldestRendered = messages[0];
                        const msgId = oldestRendered?.dataset?.messageId || oldestRendered?.querySelector('[data-message-id]')?.dataset?.messageId;
                        if (msgId) {
                            oldestLoadedMessageId = parseInt(msgId);
                        }
                        allMessagesLoaded = false;
                        isCurrentConversationEmpty = false;
                    } else {
                        console.error('Message not found for rollback');
                    }
                } else {
                    NotificationModal.error(() => window.AurvekI18n.t('chat.rollback_failed'), data.error || window.AurvekI18n.t('chat.rollback_error'));
                }
            })
            .catch(error => {
                console.error('Error rolling back conversation:', error);
                NotificationModal.error(() => window.AurvekI18n.t('chat.rollback_failed'), () => window.AurvekI18n.t('chat.unexpected_retry'));
            });
        },
        null,
        { confirmText: window.AurvekI18n.t('chat.rollback'), cancelText: window.AurvekI18n.t('chat.cancel') }
    );
}

function branchConversation(messageId, conversationId) {
    if (!messageId) {
        console.error('No messageId provided for branch');
        return;
    }

    NotificationModal.confirm(
        () => window.AurvekI18n.t('chat.branch_title'),
        () => window.AurvekI18n.t('chat.branch_confirm'),
        () => {
            secureFetch(`/api/conversations/${conversationId}/branch`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ message_id: parseInt(messageId) })
            })
            .then(response => {
                if (!response) return;
                return response.json();
            })
            .then(data => {
                if (!data) return;
                if (data.id) {
                    addConversationElement(data, data.name, null, true);
                    continueConversation(data.id, data.name, data.machine, false, null, data);
                    NotificationModal.success(() => window.AurvekI18n.t('chat.branch_created'),
                        () => window.AurvekI18n.t('chat.branch_count', { count: Number(data.messages_copied) }));
                } else {
                    NotificationModal.error(() => window.AurvekI18n.t('chat.branch_failed'), data.detail || data.error || window.AurvekI18n.t('chat.branch_error'));
                }
            })
            .catch(error => {
                console.error('Error branching conversation:', error);
                NotificationModal.error(() => window.AurvekI18n.t('chat.branch_failed'), () => window.AurvekI18n.t('chat.unexpected'));
            });
        },
        null,
        { confirmText: window.AurvekI18n.t('chat.branch'), cancelText: window.AurvekI18n.t('chat.cancel') }
    );
}


function formatCodeBlocks(html, targetElement = null) {
    const template = document.createElement('template');
    template.innerHTML = html;

    template.content.querySelectorAll('pre > code').forEach(code => {
        const pre = code.parentElement;
        if (!pre || pre.closest('.code-block')) return;

        let language = 'code';
        const match = (code.className || '').match(/language-(\S+)/);
        if (match) language = match[1];

        const rawText = code.textContent || '';
        const lines = rawText.replace(/^\n+|\n+$/g, '').split('\n');
        const commonIndent = lines.reduce((min, line) => {
            if (!line.trim()) return min;
            return Math.min(min, line.match(/^\s*/)[0].length);
        }, Infinity);
        if (commonIndent > 0 && commonIndent !== Infinity) {
            code.textContent = lines.map(line => line.slice(commonIndent)).join('\n');
        } else {
            code.textContent = lines.join('\n');
        }

        const wrapper = document.createElement('div');
        wrapper.className = 'code-block';

        const header = document.createElement('div');
        header.className = 'code-header';

        const langSpan = document.createElement('span');
        langSpan.className = 'code-language';
        langSpan.textContent = language;

        const copyBtn = document.createElement('button');
        copyBtn.type = 'button';
        copyBtn.className = 'copy-button';
        copyBtn.setAttribute('onclick', 'copyCode(this)');
        window.AurvekI18n.bindAttribute(copyBtn, 'aria-label', 'chat.copy_code');
        window.AurvekI18n.bindAttribute(copyBtn, 'title', 'chat.copy_code');

        const copyIcon = document.createElement('i');
        copyIcon.className = 'fas fa-copy';
        copyBtn.appendChild(copyIcon);

        header.appendChild(langSpan);
        header.appendChild(copyBtn);
        wrapper.appendChild(header);

        pre.parentNode.insertBefore(wrapper, pre);
        wrapper.appendChild(pre);
    });

    // Keep the exact controls we created: serializing and reparsing drops
    // their bindings and would require rediscovering them in untrusted HTML.
    if (targetElement) {
        targetElement.replaceChildren(template.content);
        return;
    }
    return template.innerHTML;
}

function copyCode(button) {
    const codeBlock = button.closest('.code-block');
    const codeEl = codeBlock.querySelector('code');
    const code = window.AurvekAnnotations
        ? window.AurvekAnnotations.getCleanElementText(codeEl)
        : codeEl.innerText;
    navigator.clipboard.writeText(code).then(() => {
        button.innerHTML = '<i class="fas fa-check"></i>';
        setTimeout(() => {
            button.innerHTML = '<i class="fas fa-copy"></i>';
        }, 2000);
    });
}

function copyToClipboard(text, icon) {
    navigator.clipboard.writeText(text).then(function() {
        icon.classList.remove('fa-copy');
        icon.classList.add('fa-check');
        setTimeout(function() {
            icon.classList.remove('fa-check');
            icon.classList.add('fa-copy');
        }, 2000);
    }).catch(function(err) {
        console.error('Error copying text: ', err);
    });
}


let currentModelAvailability = null;

function isCurrentModelUnavailable() {
    return Boolean(currentConversationId && currentModelAvailability?.enabled === false &&
        currentModelAvailability.llmId === Number(window.modelSelector?.currentLlmId));
}

function canChangeUnavailableModel() {
    const selector = window.modelSelector;
    return Boolean(selector && (!window.AurvekEmbed || window.AurvekEmbed.config?.controls?.model_selection) && !selector.forcedLlmId &&
        (window.availableModels || []).some(model =>
            model.enabled !== false && model.enabled !== 0 &&
            Number(model.id) !== Number(selector.currentLlmId) &&
            (!selector.allowedLlms || selector.allowedLlms.includes(Number(model.id)))));
}

function getModelUnavailableMessage() {
    return canChangeUnavailableModel()
        ? window.AurvekI18n.t('chat.model_unavailable_choose')
        : window.AurvekI18n.t('chat.model_unavailable_contact');
}

function refreshModelAvailabilityBanner() {
    const banner = document.getElementById('model-unavailable-banner');
    if (!banner) return;
    banner.hidden = !isCurrentModelUnavailable();
    if (banner.hidden) return;
    window.AurvekI18n.bindValue(document.getElementById('model-unavailable-text'), getModelUnavailableMessage);
    document.getElementById('change-unavailable-model-btn').hidden = !canChangeUnavailableModel();
}

function setCurrentModelAvailability(enabled, llmId) {
    if (typeof enabled !== 'boolean') return;
    currentModelAvailability = { llmId: Number(llmId), enabled };
    const model = (window.availableModels || []).find(item => Number(item.id) === Number(llmId));
    if (model && model.enabled !== enabled) {
        model.enabled = enabled;
        window.modelSelector?.populateModels(window.modelSelector.allowedLlms);
    }
    const newChatOption = document.querySelector(`#llmDropdown option[value="${Number(llmId)}"]`);
    if (newChatOption) newChatOption.disabled = !enabled;
    refreshModelAvailabilityBanner();
}

function showModelUnavailableNotice(extraMessage = '') {
    NotificationModal.warning(() => window.AurvekI18n.t('chat.model_unavailable_title'),
        () => getModelUnavailableMessage() + (typeof extraMessage === 'function' ? extraMessage() : extraMessage));
}

function showNoChatTemplate() {
    var chatWindow = document.getElementById('chat-window');
    chatWindow.innerHTML = `<div class="no-chat-message">${escapeHTML(window.AurvekI18n.t('chat.no_chat'))}</div>`;
    document.getElementById('message-text').disabled = true;
    document.querySelector('#form-message button[type="submit"]').disabled = true;
}

function sendMessage(messageText, options = {}) {
    if (incognitoSavePromise || incognitoClosePromise) {
        return false;
    }
    if (window.conversationModelIdentityUnknown) {
        NotificationModal.warning(
            () => window.AurvekI18n.t('chat.model_refresh_title'),
            () => window.AurvekI18n.t(window.AurvekEmbed ? 'embed.error' : 'chat.model_refresh')
        );
        return false;
    }
    if (window.conversationModelMutationPending) {
        NotificationModal.warning(
            () => window.AurvekI18n.t('chat.model_updating_title'),
            () => window.AurvekI18n.t('chat.model_updating')
        );
        return false;
    }

    // Check if user can send messages based on API key configuration
    if (!ApiKeyManager.canSendMessages()) {
        ApiKeyManager.handleApiKeyError({ error: 'api_keys_required', action: 'configure_api_keys' });
        return false;
    }

    if (currentConversationId === null) {
        console.error('No conversation selected');
        return false;
    }
    const sendConversationId = currentConversationId;
    const expectedLlmId = Number.parseInt(window.modelSelector?.currentLlmId, 10);
    if (!Number.isInteger(expectedLlmId) || expectedLlmId <= 0) {
        window.conversationModelIdentityUnknown = true;
        NotificationModal.warning(
            () => window.AurvekI18n.t('chat.model_refresh_title'),
            () => window.AurvekI18n.t(window.AurvekEmbed ? 'embed.error' : 'chat.model_refresh')
        );
        return false;
    }

    // Block send while images are being compressed
    if (compressionInProgress > 0) {
        NotificationModal.toast(window.AurvekI18n.t('chat.compressing'), 'info', 2000);
        return false;
    }

    const outgoingFiles = Object.freeze(Array.from(
        Array.isArray(options.filesOverride) ? options.filesOverride : attachedFiles
    ));
    const hasOutgoingAnnotations = Array.isArray(options.annotationsOverride)
        ? options.annotationsOverride.length > 0
        : Boolean(window.AurvekAnnotations?.hasPending?.());

    if (!Array.isArray(options.annotationsOverride) && window.AurvekAnnotations?.validateBeforeSend?.() === false) {
        return false;
    }
    if (!messageText.trim() && (!outgoingFiles || outgoingFiles.length === 0) && !hasOutgoingAnnotations) {
        return false;
    }

    const selectedMultiAiModels = window.multiAiManager?.enabled
        ? window.multiAiManager.selectedModels.map((model) => ({ ...model }))
        : [];
    const isMultiAiRequest = selectedMultiAiModels.length >= 2;
    if (isMultiAiRequest && outgoingFiles && outgoingFiles.length > 0) {
        NotificationModal.warning(
            'Multi-AI',
            window.AurvekI18n.t('chat.multi_files')
        );
        document.getElementById('message-text').disabled = false;
        document.getElementById('message-text').focus();
        return false;
    }

    if (window.ChatWarmup && typeof window.ChatWarmup.cancel === 'function') {
        window.ChatWarmup.cancel();
    }

    if (!Array.isArray(options.annotationsOverride) && window.AurvekAnnotations?.hasPending?.()) {
        const pendingConvId = window.AurvekAnnotations.getPendingConversationId?.();
        if (pendingConvId !== null && pendingConvId !== undefined && !conversationIdsMatch(pendingConvId, sendConversationId)) {
            window.AurvekAnnotations.clearPending();
            if (!messageText.trim() && (!outgoingFiles || outgoingFiles.length === 0)) {
                return false;
            }
        } else if (window.AurvekScratchpad?.isActive?.()) {
            const pendingTid = window.AurvekAnnotations.getPendingThreadId?.();
            const activeTid = window.AurvekScratchpad.getActiveThreadId?.();
            if (pendingTid !== null && pendingTid !== undefined && activeTid !== null && activeTid !== undefined && pendingTid !== activeTid) {
                window.AurvekAnnotations.notifyScratchpadThreadBlocked?.();
                return false;
            }
        }
    }

    const fallbackScratchpadTid = window.AurvekScratchpad?.isActive?.()
        ? (window.AurvekScratchpad.getActiveThreadId?.() ?? null)
        : null;
    if (Array.isArray(options.annotationsOverride) && options.annotationsOverride.length > 0 && window.AurvekScratchpad?.isActive?.()) {
        const overrideTid = options.annotationsThreadIdOverride;
        if (overrideTid !== undefined && overrideTid !== null && fallbackScratchpadTid !== null && overrideTid !== fallbackScratchpadTid) {
            window.AurvekAnnotations?.notifyScratchpadThreadBlocked?.();
            return false;
        }
    }
    const annotationSendSnapshot = Array.isArray(options.annotationsOverride)
        ? (options.annotationsOverride.length > 0
            ? {
                payload: options.annotationsOverride,
                items: Array.isArray(options.annotationsItemsOverride) ? options.annotationsItemsOverride : options.annotationsOverride,
                threadId: options.annotationsThreadIdOverride !== undefined ? options.annotationsThreadIdOverride : fallbackScratchpadTid,
                conversationId: String(sendConversationId),
            }
            : null)
        : (window.AurvekAnnotations?.takePendingForSend?.(sendConversationId) || null);
    const outgoingAnnotations = annotationSendSnapshot?.payload || [];
    window.AurvekAnnotations?.dismissPopovers?.();

    let annotationsRestored = false;
    function restoreOutgoingAnnotations() {
        if (annotationsRestored || !annotationSendSnapshot || !outgoingAnnotations.length) return;
        if (!conversationIdsMatch(currentConversationId, sendConversationId)) return;
        annotationsRestored = true;
        window.AurvekAnnotations?.restorePendingSnapshot?.(annotationSendSnapshot);
    }

    const scratchpadTurn = (window.AurvekScratchpad && window.AurvekScratchpad.isActive())
        ? window.AurvekScratchpad.prepareOutgoingTurn()
        : null;
    const isInPlaceChronoReply = Boolean(
        scratchpadTurn &&
        !scratchpadTurn.isNewThread &&
        scratchpadTurn.threadEl &&
        window.AurvekScratchpad?.getSort?.() === 'chronological'
    );

    // Reset auto-scroll state unless replying in-place to an earlier chronological scratchpad thread
    isUserScrolledUp = isInPlaceChronoReply;
    updateScrollBottomBtn();

    // Send the compressed message with pako
    const messageText_raw = messageText;

    let timestamp = new Date().toISOString();

    let userMessageElement = null;
    if (messageText.trim()) {
        userMessageElement = addMessage(
            'user',
            messageText_raw,
            { timestamp: convertToLocalTime(timestamp), isNewMessage: true },
            false,
            {
                type: 'text',
                text: messageText_raw,
                ...(outgoingAnnotations.length > 0 ? { annotations: outgoingAnnotations } : {}),
            },
            false,
            scratchpadTurn ? scratchpadTurn.container : null
        );
    } else if (outgoingAnnotations.length > 0 && (!outgoingFiles || outgoingFiles.length === 0)) {
        userMessageElement = addMessage(
            'user',
            '',
            { timestamp: convertToLocalTime(timestamp), isNewMessage: true },
            false,
            { type: 'text', text: '', annotations: outgoingAnnotations },
            false,
            scratchpadTurn ? scratchpadTurn.container : null
        );
    }

    // Get the user message ID
    //getLastMessageId(userMessageElement)

    const multiAiLoadingText = isMultiAiRequest
        ? window.AurvekI18n.t('chat.comparing', { count: selectedMultiAiModels.length })
        : '';

    addLoadingIndicator(multiAiLoadingText, isInPlaceChronoReply ? scratchpadTurn.container : null);

    var formData = new FormData();
    formData.append('expected_llm_id', String(expectedLlmId));
    if (scratchpadTurn) {
        if (scratchpadTurn.threadId !== null) {
            formData.append('thread_id', String(scratchpadTurn.threadId));
        }
        if (scratchpadTurn.promptId !== undefined) {
            formData.append(
                'scratchpad_prompt_id',
                scratchpadTurn.promptId === null ? 'none' : String(scratchpadTurn.promptId)
            );
        }
    }

    // Compress message with pako (maximum compression level)
    const compressedMessage = pako.deflate(messageText_raw, { level: 9 });
    formData.append('text_compressed', new Blob([compressedMessage], { type: 'application/octet-stream' }));
    formData.append('is_compressed', 'true'); // Indicate that message is compressed
    if (outgoingAnnotations.length > 0) {
        formData.append('annotations', JSON.stringify(outgoingAnnotations));
    }
    
    const reasoningSelection = getCurrentReasoningSelection();
    if ((!window.AurvekEmbed || window.AurvekEmbed.config?.controls?.reasoning) && reasoningSelection?.mode) {
        formData.append('reasoning_mode', reasoningSelection.mode);
    }
    if ((!window.AurvekEmbed || window.AurvekEmbed.config?.controls?.reasoning) && reasoningSelection?.mode === 'custom') {
        formData.append('reasoning_budget_tokens', String(reasoningSelection.budget_tokens));
    }

    if (options.pdfPageStart && options.pdfPageEnd) {
        formData.append('pdf_page_start', options.pdfPageStart);
        formData.append('pdf_page_end', options.pdfPageEnd);
        if (options.pdfRetryToken) {
            formData.append('pdf_retry_token', options.pdfRetryToken);
        }
    }

    // Multi-AI: append model IDs if active
    if (isMultiAiRequest) {
        formData.append('multi_ai_models', JSON.stringify(selectedMultiAiModels.map((model) => model.llm_id)));
    }

    const filesForRetry = outgoingFiles;
    const hadOutgoingAttachments = filesForRetry.length > 0;
    const retryRangeBaseStart = Number.isInteger(parseInt(options.pdfPageStart, 10))
        ? parseInt(options.pdfPageStart, 10)
        : 1;
    const attachmentDisplayOptions = {
        pdfPageStart: options.pdfPageStart || null,
        pdfPageEnd: options.pdfPageEnd || null,
    };
    let renderedAttachmentElements = [];
    renderedAttachmentElements.cancelled = false;
    renderedAttachmentElements.attachmentRefs = [];

    // Hoisted for error cleanup access across the entire promise chain
    let botMessageElement = null;
    let botMessageParagraph = null;
    let streamContentReceived = false;
    let persistedByServer = false;
    let streamErrorOccurred = false;
    let persistenceErrorOccurred = false;
    let streamSucceeded = false;
    let pdfTooLargeError = null;
    let pdfRangeRetryStarted = false;
    let uploadedAttachmentRefs = [];
    userStopped = false;

    const chatPerfTraceEnabled = (() => {
        try {
            const params = new URLSearchParams(window.location.search);
            return localStorage.getItem('chatPerfTrace') === '1' || params.get('chatPerfTrace') === '1';
        } catch (error) {
            return false;
        }
    })();
    const chatPerfTrace = chatPerfTraceEnabled ? {
        traceId: `chat-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`,
        startedAt: performance.now(),
        marks: [],
        firstStreamByteSeen: false,
        firstContentSeen: false,
        finished: false,
    } : null;

    function markChatPerf(name, details = {}) {
        if (!chatPerfTrace) return;
        const mark = {
            name,
            client_elapsed_ms: Math.round((performance.now() - chatPerfTrace.startedAt) * 10) / 10,
            ...details,
        };
        chatPerfTrace.marks.push(mark);
        console.debug('[chat-perf]', chatPerfTrace.traceId, mark);
    }

    function finishChatPerf(finalName = 'client_stream_done') {
        if (!chatPerfTrace || chatPerfTrace.finished) return;
        chatPerfTrace.finished = true;
        markChatPerf(finalName);
        console.table(chatPerfTrace.marks);
    }

    markChatPerf('client_send_start', {
        conversation_id: sendConversationId,
        message_chars: messageText_raw.length,
        attachment_count: outgoingFiles ? outgoingFiles.length : 0,
        multi_ai: isMultiAiRequest,
    });

    function discardUploadedRefs() {
        if (uploadedAttachmentRefs.length === 0) return;
        if (typeof discardUploadedAttachmentRefs === 'function') {
            discardUploadedAttachmentRefs(sendConversationId, uploadedAttachmentRefs);
        }
        uploadedAttachmentRefs = [];
    }

    function cleanupFailedStream(userMsgEl, botMsgEl, restoreText) {
        const hadAttachments = hadOutgoingAttachments;
        renderedAttachmentElements.cancelled = true;

        // Remove empty/partial bot bubble
        if (botMsgEl && botMsgEl.parentNode) {
            botMsgEl.remove();
        }

        // Handle user message cleanup
        if (hadAttachments) {
            // Files were sent -- keep user message in DOM for visual context
            if (restoreText) {
                restoreOutgoingAnnotations();
            }
        } else if (userMsgEl && userMsgEl.parentNode) {
            if (restoreText) {
                const originalText = userMsgEl.querySelector('p')?.textContent;
                if (originalText) {
                    document.getElementById('message-text').value = originalText;
                }
                restoreOutgoingAnnotations();
            }
            userMsgEl.remove();
        } else if (restoreText && !hadAttachments) {
            restoreOutgoingAnnotations();
        }

        removeLoadingIndicator();
        toggleSendButton(false);
        document.getElementById('message-text').disabled = false;
        const submitBtn = document.querySelector('#form-message button[type="submit"]');
        if (submitBtn) submitBtn.disabled = false;
        document.getElementById('message-text').focus();
        document.getElementById('message-text').style.height = 'auto';
    }

    function resetSendUiForActiveConversation() {
        removeLoadingIndicator();
        toggleSendButton(false);
        const textInput = document.getElementById('message-text');
        const submitBtn = document.querySelector('#form-message button[type="submit"]');
        const canEnable = currentConversationId !== null && !isCurrentConversationLocked;
        if (textInput) {
            textInput.disabled = !canEnable;
            textInput.style.height = 'auto';
        }
        if (submitBtn) submitBtn.disabled = !canEnable;
    }

    function removeRetryEcho(restoreControls = currentConversationId === sendConversationId) {
        renderedAttachmentElements.cancelled = true;
        if (userMessageElement && userMessageElement.parentNode) {
            userMessageElement.remove();
        }
        renderedAttachmentElements.forEach((el) => {
            if (el && el.parentNode) {
                el.remove();
            }
        });
        if (botMessageElement && botMessageElement.parentNode) {
            botMessageElement.remove();
        }
        if (!restoreControls) {
            return;
        }
        removeLoadingIndicator();
        toggleSendButton(false);
        const submitBtn = document.querySelector('#form-message button[type="submit"]');
        if (submitBtn) submitBtn.disabled = false;
        const textInput = document.getElementById('message-text');
        textInput.disabled = false;
        textInput.style.height = 'auto';
    }

    function showPdfRangeRetryModal(errorData) {
        if (currentConversationId !== sendConversationId) {
            removeRetryEcho(false);
            resetSendUiForActiveConversation();
            NotificationModal.warning(
                () => window.AurvekI18n.t('chat.pdf_large_title'),
                () => window.AurvekI18n.t('chat.pdf_moved')
            );
            return;
        }

        removeLoadingIndicator();
        toggleSendButton(false);
        const submitBtn = document.querySelector('#form-message button[type="submit"]');
        if (submitBtn) submitBtn.disabled = false;
        document.getElementById('message-text').disabled = false;

        if (errorData.range_retry_available === false) {
            removeRetryEcho();
            document.getElementById('message-text').value = messageText_raw;
            restoreOutgoingAnnotations();
            NotificationModal.warning(
                () => window.AurvekI18n.t('chat.pdf_large_title'),
                () => window.AurvekI18n.t('chat.pdf_existing_large')
            );
            return;
        }

        const retryPdfFiles = filesForRetry.filter((file) => file && file.type === 'application/pdf');
        if (retryPdfFiles.length !== 1) {
            removeRetryEcho();
            if (currentConversationId === sendConversationId) {
                document.getElementById('message-text').value = messageText_raw;
                restoreOutgoingAnnotations();
            }
            NotificationModal.warning(
                () => window.AurvekI18n.t('chat.pdf_large_title'),
                () => window.AurvekI18n.t('chat.pdf_one')
            );
            return;
        }

        const pages = parseInt(errorData.retry_pages || errorData.pages || 0, 10);
        const maxPage = pages > 0 ? pages : 1000;
        const suggestedPageEnd = parseInt(errorData.suggested_page_end || 0, 10);
        const defaultEnd = Number.isInteger(suggestedPageEnd) && suggestedPageEnd > 0
            ? Math.min(maxPage, suggestedPageEnd)
            : Math.min(maxPage, 100);
        const filename = (errorData.retry_filename || errorData.filename)
            ? escapeHtml(errorData.retry_filename || errorData.filename)
            : 'document.pdf';
        const retryHint = errorData.retry_hint
            ? `<div class="pdf-range-provider-error">${escapeHtml(window.AurvekEmbed ? window.AurvekI18n.t('embed.error') : errorData.retry_hint)}</div>`
            : '';
        const contextPdfNote = parseInt(errorData.context_pdf_count || 0, 10) > 0
            ? `<p class="pdf-range-context-note">${escapeHTML(window.AurvekI18n.t('chat.pdf_previous_ignored'))}</p>`
            : '';
        const html = `
            <div class="pdf-range-retry">
                <p class="pdf-range-explanation">${escapeHTML(window.AurvekI18n.t('chat.pdf_large'))}</p>
                <p class="pdf-range-file">${pages ? escapeHTML(window.AurvekI18n.t('chat.pdf_pages', { filename: errorData.retry_filename || errorData.filename || 'document.pdf', count: pages })) : filename}</p>
                ${contextPdfNote}
                <div class="pdf-range-inputs">
                    <label for="pdf-range-start">${escapeHTML(window.AurvekI18n.t('chat.from_page'))}</label>
                    <input id="pdf-range-start" class="form-control" type="number" min="1" max="${maxPage}" value="1">
                    <label for="pdf-range-end">${escapeHTML(window.AurvekI18n.t('chat.to_page'))}</label>
                    <input id="pdf-range-end" class="form-control" type="number" min="1" max="${maxPage}" value="${defaultEnd}">
                </div>
                <div id="pdf-range-error" class="pdf-range-error" style="display:none;"></div>
                ${retryHint}
            </div>
        `;
        let rangeActionTaken = false;

        NotificationModal.confirm(
            () => window.AurvekI18n.t('chat.pdf_large_title'),
            html,
            (modal) => {
                if (currentConversationId !== sendConversationId) {
                    rangeActionTaken = true;
                    modal.hide();
                    removeRetryEcho(false);
                    NotificationModal.warning(
                        () => window.AurvekI18n.t('chat.conversation_changed'),
                        () => window.AurvekI18n.t('chat.pdf_return')
                    );
                    return;
                }
                const start = parseInt(document.getElementById('pdf-range-start')?.value || '', 10);
                const end = parseInt(document.getElementById('pdf-range-end')?.value || '', 10);
                const errorEl = document.getElementById('pdf-range-error');
                if (!Number.isInteger(start) || !Number.isInteger(end) || start < 1 || end < start || end > maxPage) {
                    if (errorEl) {
                        window.AurvekI18n.bindValue(errorEl, () => window.AurvekI18n.t('chat.pdf_range_invalid', { max: new Intl.NumberFormat(window.AurvekI18n.locale).format(maxPage) }));
                        errorEl.style.display = 'block';
                    }
                    return;
                }
                if ((end - start + 1) > 1000) {
                    if (errorEl) {
                        window.AurvekI18n.bindText(errorEl, 'chat.pdf_max_pages');
                        errorEl.style.display = 'block';
                    }
                    return;
                }
                rangeActionTaken = true;
                pdfRangeRetryStarted = true;
                modal.hide();
                removeRetryEcho();
                const absoluteStart = retryRangeBaseStart + start - 1;
                const absoluteEnd = retryRangeBaseStart + end - 1;
                const retryAccepted = sendMessage(messageText_raw, {
                    filesOverride: filesForRetry,
                    annotationsOverride: outgoingAnnotations,
                    annotationsItemsOverride: annotationSendSnapshot?.items || outgoingAnnotations,
                    annotationsThreadIdOverride: annotationSendSnapshot?.threadId ?? null,
                    pdfPageStart: absoluteStart,
                    pdfPageEnd: absoluteEnd,
                    pdfRetryToken: errorData.retry_token || null
                });
                if (retryAccepted === false && currentConversationId === sendConversationId) {
                    document.getElementById('message-text').value = messageText_raw;
                    restoreOutgoingAnnotations();
                }
            },
            () => {
                rangeActionTaken = true;
                removeRetryEcho();
                if (currentConversationId === sendConversationId) {
                    document.getElementById('message-text').value = messageText_raw;
                    restoreOutgoingAnnotations();
                }
            },
            {
                type: 'warning',
                confirmText: () => window.AurvekI18n.t('chat.send_range'),
                cancelText: () => window.AurvekI18n.t('chat.dont_send'),
                allowHtml: true,
                hideOnConfirm: false
            }
        );

        const modalEl = NotificationModal._modalElement;
        if (modalEl) {
            window.AurvekI18n.bindText(modalEl.querySelector('.pdf-range-explanation'), 'chat.pdf_large');
            window.AurvekI18n.bindText(modalEl.querySelector('.pdf-range-context-note'), 'chat.pdf_previous_ignored');
            window.AurvekI18n.bindText(modalEl.querySelector('label[for="pdf-range-start"]'), 'chat.from_page');
            window.AurvekI18n.bindText(modalEl.querySelector('label[for="pdf-range-end"]'), 'chat.to_page');
            if (pages) window.AurvekI18n.bindText(modalEl.querySelector('.pdf-range-file'), 'chat.pdf_pages', {
                filename: errorData.retry_filename || errorData.filename || 'document.pdf', count: pages,
            });
            if (window.AurvekEmbed) window.AurvekI18n.bindText(modalEl.querySelector('.pdf-range-provider-error'), 'embed.error');
            modalEl.addEventListener('hidden.bs.modal', () => {
                if (rangeActionTaken || pdfRangeRetryStarted) return;
                rangeActionTaken = true;
                removeRetryEcho();
                if (currentConversationId === sendConversationId) {
                    document.getElementById('message-text').value = messageText_raw;
                    restoreOutgoingAnnotations();
                }
            }, { once: true });
        }
    }

    controller = new AbortController();
    const signal = controller.signal;
    const attachmentTimeoutMessage = window.AurvekI18n.t('chat.attachment_timeout');

    toggleSendButton(true);

    Promise.resolve()
    .then(() => {
        if (!hadOutgoingAttachments) {
            return [];
        }
        if (typeof uploadAttachmentsForMessage !== 'function') {
            const error = new Error(window.AurvekI18n.t('chat.upload_unavailable'));
            error.uploadFailed = true;
            throw error;
        }
        return uploadAttachmentsForMessage(
            filesForRetry,
            sendConversationId,
            {
                ...attachmentDisplayOptions,
                signal,
            }
        );
    })
    .then((uploadedElements) => {
        if (uploadedElements && uploadedElements.length) {
            renderedAttachmentElements = uploadedElements;
            if (scratchpadTurn && scratchpadTurn.container) {
                uploadedElements.forEach((el) => {
                    if (el && el.parentElement !== scratchpadTurn.container) {
                        scratchpadTurn.container.appendChild(el);
                    }
                });
            }
            if (!userMessageElement && outgoingAnnotations.length > 0 && uploadedElements[0]) {
                window.AurvekAnnotations?.renderMessageAnnotationsHeader?.(uploadedElements[0], outgoingAnnotations);
            }
            const refs = (uploadedElements.attachmentRefs || [])
                .map((attachment) => attachment.attachment_ref)
                .filter(Boolean);
            if (refs.length > 0) {
                uploadedAttachmentRefs = refs;
                formData.append('attachment_refs', JSON.stringify(refs));
            }
        }
        if (hadOutgoingAttachments && !formData.has('attachment_refs')) {
            const error = new Error(window.AurvekI18n.t('chat.upload_incomplete'));
            error.uploadFailed = true;
            throw error;
        }
        if (!options.filesOverride && hadOutgoingAttachments &&
            typeof window.removeAttachedFileBatch === 'function') {
            window.removeAttachedFileBatch(filesForRetry);
        }
        markChatPerf('client_fetch_start');
        const fetchHeaders = chatPerfTrace ? {
            'X-Chat-Trace': '1',
            'X-Chat-Trace-Id': chatPerfTrace.traceId,
            'X-Chat-Client-Sent-At': String(Date.now()),
        } : undefined;
        return secureFetch(`/api/conversations/${sendConversationId}/messages`, {
            method: 'POST',
            body: formData,
            signal: signal,
            headers: fetchHeaders,
        });
    })
    .then(response => {
        if (response) {
            markChatPerf('client_headers_received', { status: response.status });
        }

        const extractServerError = (resp) => {
            if (!resp) return Promise.resolve(window.AurvekI18n.t('chat.request_failed_generic'));
            if (resp.status === 524) {
                return Promise.resolve(attachmentTimeoutMessage);
            }
            return resp.clone().json()
                .then((body) => {
                    if (!body || typeof body !== 'object') return window.AurvekI18n.t('chat.request_failed', { status: resp.status });
                    return body.error || body.message || body.detail || window.AurvekI18n.t('chat.request_failed', { status: resp.status });
                })
                .catch(() => window.AurvekI18n.t('chat.request_failed', { status: resp.status }));
        };

        if (!response) {
            // secureFetch returned null (session expired)
            discardUploadedRefs();
            return null;
        }
        if (response.status === 401) {
            discardUploadedRefs();
            return response.json().then(data => {
                if (data.redirect) {
                    if (window.AurvekEmbed) window.AurvekEmbed.sessionExpired();
                    else window.location.href = data.redirect;
                    return null;
                }
            });
        }
        if (response.status === 403) {
            discardUploadedRefs();
            cleanupFailedStream(userMessageElement, botMessageElement, true);
            document.getElementById('loading-indicator').style.display = 'none';

            // Try to parse response to distinguish app-level lock from external block (e.g. Cloudflare WAF)
            return response.clone().json().then(body => {
                const isAppLock = body.error_code === 'conversation_locked';
                if (isAppLock) {
                    // Conversation is locked (e.g. watchdog force-lock)
                    isCurrentConversationLocked = true;
                    const lockedBanner = document.getElementById('locked-conversation-banner');
                    if (lockedBanner) lockedBanner.style.display = 'flex';
                    notifyConversationChannelControls();
                    const msgInput = document.getElementById('message-text');
                    window.AurvekI18n.bindAttribute(msgInput, 'placeholder', 'chat.locked');
                    msgInput.disabled = true;
                    const submitBtn = document.querySelector('#form-message button[type="submit"]');
                    if (submitBtn) submitBtn.disabled = true;
                    refreshActiveConversation();
                } else {
                    // JSON 403 but not a lock
                    const msg = body?.error || body?.message || body?.detail || window.AurvekI18n.t('chat.request_blocked');
                    NotificationModal.error(() => window.AurvekI18n.t('chat.blocked_title'),
                        window.AurvekEmbed ? () => embeddedErrorText(body) : String(msg));
                }
                return null;
            }).catch(() => {
                // Non-JSON 403 = external block (Cloudflare WAF, firewall, etc.) — NOT a conversation lock
                NotificationModal.error(() => window.AurvekI18n.t('chat.blocked_title'), () => window.AurvekI18n.t('chat.security_blocked'));
                console.warn('Message blocked by external security filter (403). The conversation is NOT locked.');
                return null;
            });
        }

        if (!response.ok) {
            return response.clone().json()
                .then((body) => {
                    if (body && (body.error_code === 'pdf_too_large' || body.pdf_too_large === true)) {
                        pdfTooLargeError = body;
                        discardUploadedRefs();
                        showPdfRangeRetryModal(body);
                        return null;
                    }
                    if (body?.error === 'wellbeing_pause_required' || body?.error === 'wellbeing_pause_active') {
                        discardUploadedRefs();
                        const sameChat = conversationIdsMatch(currentConversationId, sendConversationId);
                        removeRetryEcho(sameChat);
                        if (sameChat) {
                            document.getElementById('message-text').value = messageText_raw;
                            restoreOutgoingAnnotations();
                        } else resetSendUiForActiveConversation();
                        if (scratchpadTurn) window.AurvekScratchpad?.onTurnFailed(scratchpadTurn, body.error);
                        const message = body.message || window.AurvekI18n.t('chat_errors.' + body.error);
                        NotificationModal.toast(message + (hadOutgoingAttachments
                            ? ' ' + window.AurvekI18n.t('chat.reattach') : ''), 'warning');
                        return null;
                    }
                    if (body?.error_code === 'model_unavailable') {
                        discardUploadedRefs();
                        removeRetryEcho();
                        if (scratchpadTurn && window.AurvekScratchpad) {
                            window.AurvekScratchpad.onTurnFailed(scratchpadTurn, null);
                        }
                        if (conversationIdsMatch(currentConversationId, sendConversationId)) {
                            document.getElementById('message-text').value = messageText_raw;
                            restoreOutgoingAnnotations();
                            setCurrentModelAvailability(false, body.llm_id || expectedLlmId);
                            showModelUnavailableNotice(() => hadOutgoingAttachments
                                ? ' ' + window.AurvekI18n.t('chat.reattach') : '');
                        } else {
                            NotificationModal.warning(() => window.AurvekI18n.t('chat.model_unavailable_title'),
                                () => window.AurvekI18n.t('chat.model_previous_unavailable'));
                        }
                        return null;
                    }
                    if (body && (
                        body.error_code === 'conversation_model_changed' ||
                        body.error_code === 'expected_llm_id_required'
                    )) {
                        discardUploadedRefs();
                        removeRetryEcho();
                        if (scratchpadTurn && window.AurvekScratchpad) {
                            window.AurvekScratchpad.onTurnFailed(scratchpadTurn, null);
                        }
                        if (conversationIdsMatch(
                            currentConversationId,
                            sendConversationId
                        )) {
                            document.getElementById('message-text').value = messageText_raw;
                            restoreOutgoingAnnotations();
                        }
                        if (conversationIdsMatch(
                            currentConversationId,
                            sendConversationId
                        )) {
                            window.conversationModelIdentityUnknown = true;
                        }
                        if (window.modelSelector) {
                            window.modelSelector.invalidateCachedModel(sendConversationId);
                            void window.modelSelector.reconcileConversationModelIdentity(
                                sendConversationId
                            );
                        }
                        NotificationModal.warning(
                            () => window.AurvekI18n.t('chat.model_changed_title'),
                            () => (window.AurvekEmbed ? embeddedErrorText(body)
                                : (body.message || window.AurvekI18n.t('chat.model_review'))) +
                                (hadOutgoingAttachments ? ' ' + window.AurvekI18n.t('chat.reattach') : '')
                        );
                        return null;
                    }
                    discardUploadedRefs();
                    cleanupFailedStream(userMessageElement, botMessageElement, true);
                    if (scratchpadTurn && window.AurvekScratchpad) {
                        window.AurvekScratchpad.onTurnFailed(scratchpadTurn, body?.error_code || null);
                    }
                    const msg = body?.error || body?.message || body?.detail || window.AurvekI18n.t('chat.request_failed', { status: response.status });
                    showProviderAwareError(window.AurvekI18n.t('chat.send_failed'), String(msg), body);
                    return null;
                })
                .catch(() => {
                    discardUploadedRefs();
                    cleanupFailedStream(userMessageElement, botMessageElement, true);
                    if (scratchpadTurn && window.AurvekScratchpad) {
                        window.AurvekScratchpad.onTurnFailed(scratchpadTurn, null);
                    }
                    return extractServerError(response).then((msg) => {
                        showProviderAwareError(window.AurvekI18n.t('chat.send_failed'), String(msg));
                        return null;
                    });
                });
        }

        if (!response.body) {
            discardUploadedRefs();
            cleanupFailedStream(userMessageElement, botMessageElement, true);
            showProviderAwareError(window.AurvekI18n.t('chat.send_failed'), window.AurvekI18n.t('chat.no_stream'));
            return null;
        }

        return response.body.getReader();
    })
    .then(reader => {
        if (!reader) return; // If there was redirection, reader will be undefined

        const sseDecoder = new TextDecoder('utf-8');
        let sseBuffer = '';
        let abandonedPdfErrorHandled = false;

        function parseSseLines(value) {
            sseBuffer += sseDecoder.decode(value, { stream: true });
            const lines = sseBuffer.split('\n');
            sseBuffer = lines.pop();
            return lines;
        }

        function rememberPdfTooLargeError(parsedData) {
            if (parsedData && (parsedData.error_code === 'pdf_too_large' || parsedData.pdf_too_large === true)) {
                pdfTooLargeError = parsedData;
                streamErrorOccurred = true;
                return true;
            }
            return false;
        }

        function inspectAbandonedSseForPdfError(lines) {
            for (const line of lines) {
                if (!line.startsWith('data: ')) continue;
                const data = line.slice(6).trim();
                if (!data || data === '[DONE]' || !data.startsWith('{')) continue;
                try {
                    const parsedData = JSON.parse(data);
                    if (rememberPdfTooLargeError(parsedData)) {
                        return true;
                    }
                } catch (err) {
                    // Ignore malformed partial events while draining; normal render path handles visible errors.
                }
            }
            return false;
        }

        function drainStreamSilently() {
            return reader.read().then(({ done, value }) => {
                if (done) {
                    if (pdfTooLargeError && !pdfRangeRetryStarted && !abandonedPdfErrorHandled) {
                        abandonedPdfErrorHandled = true;
                        showPdfRangeRetryModal(pdfTooLargeError);
                    }
                    return;
                }
                if (inspectAbandonedSseForPdfError(parseSseLines(value)) && !pdfRangeRetryStarted && !abandonedPdfErrorHandled) {
                    abandonedPdfErrorHandled = true;
                    showPdfRangeRetryModal(pdfTooLargeError);
                }
                return drainStreamSilently();
            }).catch(() => {});
        }

        function abandonStreamRender() {
            renderedAttachmentElements.cancelled = true;
            if (botMessageElement && botMessageElement.parentNode) {
                botMessageElement.remove();
            }
            resetSendUiForActiveConversation();
            return drainStreamSilently();
        }

        if (currentConversationId !== sendConversationId) {
            return abandonStreamRender();
        }

        let botMessageText = '';
        let endConversation = false;
        let newMessageId = null;
        let newUserMessageId = null;
        let resolvedScratchpadThreadId = scratchpadTurn ? scratchpadTurn.threadId : null;
        let resolvedScratchpadThread = null;
        let updatedChatName = null;
        let streamCitations = null;
        let queuedForActivePhone = false;
        let staleChannelTurn = false;

        // Create the bot message element before starting to read the stream
        botMessageElement = document.createElement('div');
        botMessageElement.classList.add('message', 'text-white', 'bot');
        botMessageElement.dataset.conversationId = sendConversationId;
        if (outgoingAnnotations.length > 0) {
            botMessageElement._referencedAnnotations = outgoingAnnotations.map((a, idx) => ({
                index: idx + 1,
                selected_text: a.selected_text,
                comment: a.comment,
            }));
        }
        if (userMessageElement) {
            userMessageElement.dataset.conversationId = sendConversationId;
        }

        // Create the container for the avatar and the message
        const messageContentContainer = document.createElement('div');
        messageContentContainer.classList.add('message-content-container');

        // Create the avatar container
        const avatarContainer = createAvatar('bot');

        // Add avatar to message container
        messageContentContainer.appendChild(avatarContainer);

        // Create the div for the message content
        const messageContent = document.createElement('div');
        messageContent.classList.add('message-content');

        botMessageParagraph = null;
        let multiAiCarousel = null;
        if (isMultiAiRequest) {
            botMessageElement.classList.add('multi-ai-message');
            multiAiCarousel = createMultiAiCarousel(selectedMultiAiModels);
            botMessageElement._multiAiCarousel = multiAiCarousel;
            messageContent.appendChild(multiAiCarousel);
        } else {
            botMessageParagraph = document.createElement('p');
            messageContent.appendChild(botMessageParagraph);
        }

        // Add message content to message container
        messageContentContainer.appendChild(messageContent);

        // Add message container to main message div
        botMessageElement.appendChild(messageContentContainer);

        const botTargetContainer = (scratchpadTurn && scratchpadTurn.container)
            ? scratchpadTurn.container
            : document.getElementById('chat-messages-container');
        botTargetContainer.appendChild(botMessageElement);

        // Add icons to bot message
        const infoContainer = document.createElement('div');
        infoContainer.classList.add('message-info');
        const iconContainer = document.createElement('div');
        iconContainer.classList.add('icon-container');

        const getCurrentBotText = () => {
            const rawText = isMultiAiRequest
                ? (getActiveMultiAiSlideText(botMessageElement) || botMessageText)
                : botMessageText;
            return botMessageElement._referencedAnnotations?.length && window.AurvekAnnotations
                ? window.AurvekAnnotations.formatTextForCopyOrTts(rawText, botMessageElement._referencedAnnotations)
                : rawText;
        };

        const audioIcon = createIcon('fa-volume-up', 'inline', () => textToSpeech(getCurrentBotText(), user_id, sendConversationId, audioIcon, 'bot'));
        audioIcon.classList.add('message-audio-action');
        audioIcon.dataset.audioSource = 'tts';
        audioIcon.setAttribute('role', 'button');
        audioIcon.tabIndex = 0;
        audioIcon.onkeydown = event => {
            if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); audioIcon.click(); }
        };
        audioIcon.dataset.baseIcon = 'fa-volume-up';
        window.AurvekI18n.bindAttribute(audioIcon, 'title', 'chat.read_aloud');
        const bookmarkIcon = createIcon('fa-bookmark', 'none', function() {
            const messageElement = this.closest('.message');
            const messageId = messageElement ? messageElement.dataset.messageId : null;
            if (messageId) {
                toggleBookmark(messageId, sendConversationId, this);
            } else {
                console.error('Could not find message ID to mark as favorite');
            }
        });
        window.AurvekI18n.bindAttribute(bookmarkIcon, 'title', 'chat.bookmark_add');
        const copyIcon = createIcon('fa-copy', 'none', () => copyToClipboard(getCurrentBotText(), copyIcon));
        window.AurvekI18n.bindAttribute(copyIcon, 'title', 'chat.copy_text');
        accessibleCopyControl(copyIcon);
        const branchIcon = createIcon('fa-code-branch', 'none', () => branchConversation(newMessageId, sendConversationId));
        window.AurvekI18n.bindAttribute(branchIcon, 'title', 'chat.branch_here');
        const rollbackIcon = createIcon('fa-level-up-alt', 'none', () => rollbackConversation(newMessageId, sendConversationId));
        window.AurvekI18n.bindAttribute(rollbackIcon, 'title', 'chat.rollback_here');

        iconContainer.appendChild(audioIcon);
        iconContainer.appendChild(bookmarkIcon);
        if (!scratchpadTurn) {
            iconContainer.appendChild(rollbackIcon);
        }
        iconContainer.appendChild(copyIcon);
        if (!scratchpadTurn) {
            iconContainer.appendChild(branchIcon);
        } else {
            const replyIcon = createIcon('fa-reply', 'none', function() {
                const threadEl = this.closest('.scratchpad-thread');
                const tid = threadEl ? threadEl.dataset.threadId : null;
                if (tid && window.AurvekScratchpad) {
                    window.AurvekScratchpad.anchorThread(tid, { focusComposer: true });
                }
            });
            replyIcon.classList.add('scratchpad-reply-icon');
            window.AurvekI18n.bindAttribute(replyIcon, 'title', 'chat_ui.scratchpad.reply_thread');
            iconContainer.appendChild(replyIcon);
        }

        const timeSpan = document.createElement('span');
        infoContainer.appendChild(iconContainer);
        infoContainer.appendChild(timeSpan);
        messageContent.appendChild(infoContainer);

        function createIcon(iconClass, styleDisplay, onClickFunction, messageId = null) {
            const icon = document.createElement('i');
            icon.classList.add('fas', iconClass);
            icon.style.cursor = 'pointer';
            icon.style.display = styleDisplay;
            if (messageId && (iconClass === 'fa-level-up-alt' || iconClass === 'fa-code-branch')) {
                icon.setAttribute('data-message-id', messageId);
                if (iconClass === 'fa-level-up-alt') {
                    icon.onclick = function() {
                        rollbackConversation(this.getAttribute('data-message-id'), sendConversationId);
                    };
                } else {
                    icon.onclick = function() {
                        branchConversation(this.getAttribute('data-message-id'), sendConversationId);
                    };
                }
            } else {
                icon.onclick = onClickFunction;
            }
            return icon;
        }

        let lastChronoScrollAt = 0;
        function scrollTurnIntoView(force = false) {
            if (isInPlaceChronoReply) {
                const now = Date.now();
                if (!force && now - lastChronoScrollAt < 180) return;
                lastChronoScrollAt = now;
                const target = botMessageElement || userMessageElement;
                if (target && target.isConnected) {
                    target.scrollIntoView({ behavior: 'auto', block: 'nearest' });
                }
                return;
            }
            scrollToBottomIfNeeded();
        }

        removeLoadingIndicator();
        // Reset text field to original size
        document.getElementById('message-text').style.height = 'auto';
        addLoadingIndicator(multiAiLoadingText, isInPlaceChronoReply ? scratchpadTurn.container : null);
        scrollTurnIntoView(true);

        function readStream() {
            if (currentConversationId !== sendConversationId) {
                return abandonStreamRender();
            }
            return reader.read().then(({ done, value }) => {
                if (currentConversationId !== sendConversationId) {
                    return abandonStreamRender();
                }
                if (done) {
                    finishChatPerf();
                    refreshMemoryHealthBanner();
                    if (userStopped && !streamContentReceived && !persistedByServer) {
                        if (botMessageElement?.parentNode) botMessageElement.remove();
                        if (userMessageElement?.parentNode && !hadOutgoingAttachments) {
                            const inputEl = document.getElementById('message-text');
                            if (messageText_raw && inputEl && !inputEl.value && conversationIdsMatch(currentConversationId, sendConversationId)) {
                                inputEl.value = messageText_raw;
                            }
                            userMessageElement.remove();
                        }
                        restoreOutgoingAnnotations();
                        toggleSendButton(false);
                        return;
                    }
                    if (pdfTooLargeError && !pdfRangeRetryStarted) {
                        showPdfRangeRetryModal(pdfTooLargeError);
                        return;
                    }
                    if (staleChannelTurn) {
                        cleanupFailedStream(userMessageElement, botMessageElement, true);
                        return;
                    }
                    if (persistenceErrorOccurred) {
                        toggleSendButton(false);
                        initializeNewImages(botMessageElement);
                        return;
                    }
                    if (queuedForActivePhone) {
                        if (botMessageElement?.parentNode) botMessageElement.remove();
                    }
                    if (!streamContentReceived && !streamErrorOccurred && !persistedByServer) {
                        cleanupFailedStream(userMessageElement, botMessageElement, true);
                        const hadAttachments = hadOutgoingAttachments;
                        if (hadAttachments) {
                            NotificationModal.error(() => window.AurvekI18n.t('chat.empty_response'),
                                () => window.AurvekI18n.t('chat.empty_files'));
                        } else {
                            NotificationModal.error(() => window.AurvekI18n.t('chat.empty_response'),
                                () => window.AurvekI18n.t('chat.empty_restored'));
                        }
                        return;
                    }
                    if (streamErrorOccurred && !streamContentReceived && !persistedByServer) {
                        cleanupFailedStream(userMessageElement, botMessageElement, true);
                        return;
                    }
                    streamSucceeded = true;
                    toggleSendButton(false);
                    initializeNewImages(botMessageElement);
                    if (updatedChatName) {
                        updateActiveChatName(updatedChatName);
                    }
                    return;
                }
                if (chatPerfTrace && !chatPerfTrace.firstStreamByteSeen) {
                    chatPerfTrace.firstStreamByteSeen = true;
                    markChatPerf('client_first_stream_byte', { bytes: value ? value.byteLength : 0 });
                }
                const lines = parseSseLines(value);
        
                for (const line of lines) {
                    if (line.startsWith('data: ')) {
                        const data = line.slice(6).trim();

                        if (data === '[DONE]') {
                            finishChatPerf();
                            refreshMemoryHealthBanner();
                            if (userStopped && !streamContentReceived && !persistedByServer) {
                                if (botMessageElement?.parentNode) botMessageElement.remove();
                                if (userMessageElement?.parentNode && !hadOutgoingAttachments) {
                                    const inputEl = document.getElementById('message-text');
                                    if (messageText_raw && inputEl && !inputEl.value && conversationIdsMatch(currentConversationId, sendConversationId)) {
                                        inputEl.value = messageText_raw;
                                    }
                                    userMessageElement.remove();
                                }
                                restoreOutgoingAnnotations();
                                toggleSendButton(false);
                                return;
                            }
                            if (pdfTooLargeError && !pdfRangeRetryStarted) {
                                showPdfRangeRetryModal(pdfTooLargeError);
                                return;
                            }
                            if (staleChannelTurn) {
                                cleanupFailedStream(userMessageElement, botMessageElement, true);
                                return;
                            }
                            if (persistenceErrorOccurred) {
                                toggleSendButton(false);
                                initializeNewImages(botMessageElement);
                                return;
                            }
                            if (queuedForActivePhone) {
                                if (botMessageElement?.parentNode) botMessageElement.remove();
                            }
                            if (!streamContentReceived && !streamErrorOccurred && !persistedByServer) {
                                cleanupFailedStream(userMessageElement, botMessageElement, true);
                                const hadAttachments = hadOutgoingAttachments;
                                if (hadAttachments) {
                                    NotificationModal.error(() => window.AurvekI18n.t('chat.empty_response'),
                                        () => window.AurvekI18n.t('chat.empty_files'));
                                } else {
                                    NotificationModal.error(() => window.AurvekI18n.t('chat.empty_response'),
                                        () => window.AurvekI18n.t('chat.empty_restored'));
                                }
                                return;
                            }
                            if (streamErrorOccurred && !streamContentReceived && !persistedByServer) {
                                cleanupFailedStream(userMessageElement, botMessageElement, true);
                                return;
                            }
                            streamSucceeded = true;
                            toggleSendButton(false);
                            initializeNewImages(botMessageElement);
                            return;
                        }
                        try {
                            const parsedData = JSON.parse(data);

                            if (parsedData.type === 'perf_trace') {
                                markChatPerf(`server:${parsedData.name}`, {
                                    server_elapsed_ms: parsedData.elapsed_ms,
                                    trace_id: parsedData.trace_id,
                                    machine: parsedData.machine,
                                    model: parsedData.model,
                                    input_tokens: parsedData.input_tokens,
                                    output_tokens: parsedData.output_tokens,
                                    provider_tool_count: parsedData.provider_tool_count,
                                });
                                continue;
                            }
                            if (parsedData.type === 'memory_health') {
                                setCurrentMemoryHealth(parsedData.memory_health || null);
                                continue;
                            }

                            // Handle actions from AI welfare system
                            if (parsedData.action === 'end_conversation') {
                                endConversation = true;
                                isCurrentConversationLocked = true;
                                // Update UI to show locked state
                                const selectedChat = document.querySelector(`.list-group-item[data-conversation-id="${sendConversationId}"]`);
                                if (selectedChat) {
                                    selectedChat.dataset.locked = 'true';
                                    selectedChat.classList.add('conversation-locked');
                                    // Update icon in sidebar
                                    const nameSpan = selectedChat.querySelector('.chat-name');
                                    if (nameSpan && !nameSpan.querySelector('.fa-comment-slash')) {
                                        const chatText = nameSpan.textContent;
                                        nameSpan.innerHTML = `<i class="fas fa-comment-slash" title="${escapeHTML(window.AurvekI18n.t('chat.locked'))}"></i> ${escapeHTML(chatText)}`;
                                    }
                                }
                                // Show locked banner
                                if (currentConversationId === sendConversationId) {
                                    const lockedBanner = document.getElementById('locked-conversation-banner');
                                    if (lockedBanner) lockedBanner.style.display = 'flex';
                                }
                                notifyConversationChannelControls();
                            }
                            // Note: pass_turn action sends '🚩' as content, which displays
                            // as a normal bot message. No special handling needed.

                            // Handle thinking tokens streaming
                            if (parsedData.type === 'thinking_start') {
                                if (messageContent && botMessageParagraph) {
                                    const existing = messageContent.querySelector('.thinking-block');
                                    if (existing) {
                                        // Reuse existing block: reopen and add separator
                                        existing.open = true;
                                        const summary = existing.querySelector('summary');
                                        if (summary) window.AurvekI18n.bindText(summary, 'chat.thinking');
                                        const content = existing.querySelector('.thinking-content');
                                        if (content) content.textContent += '\n\n---\n\n';
                                    } else {
                                        const details = document.createElement('details');
                                        details.className = 'thinking-block';
                                        details.open = true;
                                        const summary = document.createElement('summary');
                                        window.AurvekI18n.bindText(summary, 'chat.thinking');
                                        const content = document.createElement('pre');
                                        content.className = 'thinking-content';
                                        details.appendChild(summary);
                                        details.appendChild(content);
                                        messageContent.insertBefore(details, botMessageParagraph);
                                    }
                                }
                            } else if (parsedData.type === 'thinking') {
                                const thinkingContent = messageContent?.querySelector('.thinking-content');
                                if (thinkingContent && parsedData.thinking) {
                                    thinkingContent.textContent += parsedData.thinking;
                                    thinkingContent.scrollTop = thinkingContent.scrollHeight;
                                    scrollToBottomIfNeeded();
                                }
                            } else if (parsedData.type === 'thinking_end') {
                                const thinkingBlock = messageContent?.querySelector('.thinking-block');
                                if (thinkingBlock) {
                                    thinkingBlock.open = false;
                                    const summary = thinkingBlock.querySelector('summary');
                                    if (summary) window.AurvekI18n.bindText(summary, 'chat.thought_unsaved');
                                }
                            } else if (parsedData.updated_chat_name) {
                                updateActiveChatName(parsedData.updated_chat_name);
                            } else if (parsedData.multi_ai && multiAiCarousel?._multiAiApi) {
                                streamContentReceived = true;
                                multiAiCarousel._multiAiApi.appendChunk(parsedData.llm_id, parsedData.content || '');
                                botMessageText = getActiveMultiAiSlideText(botMessageElement);
                                scrollToBottomIfNeeded();
                            } else if (parsedData.multi_ai_done && multiAiCarousel?._multiAiApi) {
                                multiAiCarousel._multiAiApi.markSlideDone(parsedData.llm_id);
                            } else if (parsedData.multi_ai_error && multiAiCarousel?._multiAiApi) {
                                if (parsedData.provider_health) {
                                    setCurrentProviderHealth(parsedData.provider_health);
                                }
                                multiAiCarousel._multiAiApi.setSlideError(parsedData.llm_id, parsedData.error || window.AurvekI18n.t('chat.unknown_error'));
                                scrollToBottomIfNeeded();
                            } else if (parsedData.terminal === 'queued_for_active_phone') {
                                queuedForActivePhone = true;
                                persistedByServer = true;
                                streamContentReceived = true;
                                if (parsedData.message_id) {
                                    newUserMessageId = parsedData.message_id;
                                }
                            } else if (parsedData.terminal === 'stale_channel_turn') {
                                staleChannelTurn = true;
                                streamErrorOccurred = true;
                                streamContentReceived = false;
                                if (botMessageElement?.parentNode) {
                                    botMessageElement.remove();
                                }
                            } else if (parsedData.persistence_error === true) {
                                const warningText = window.AurvekEmbed ? embeddedErrorText(parsedData)
                                    : parsedData.error || window.AurvekI18n.t('chat.response_copy');
                                console.error('Response persistence error:', warningText);
                                streamErrorOccurred = true;
                                persistenceErrorOccurred = true;
                                copyIcon.style.display = 'inline';
                                if (parsedData.provider_health) {
                                    setCurrentProviderHealth(parsedData.provider_health);
                                }
                                if (multiAiCarousel?._multiAiApi) {
                                    multiAiCarousel._multiAiApi.setGlobalError(warningText);
                                } else if (botMessageParagraph && !botMessageParagraph.querySelector('.message-persistence-warning')) {
                                    const warningEl = document.createElement('span');
                                    warningEl.className = 'message-persistence-warning text-warning d-block mt-2';
                                    warningEl.setAttribute('role', 'alert');
                                    if (window.AurvekEmbed) window.AurvekI18n.bindText(warningEl, embeddedErrorKey(parsedData));
                                    else warningEl.textContent = warningText;
                                    botMessageParagraph.appendChild(warningEl);
                                }
                                NotificationModal.warning(() => window.AurvekI18n.t('chat.unsaved_response'),
                                    window.AurvekEmbed ? () => embeddedErrorText(parsedData) : warningText);
                                scrollToBottomIfNeeded();
	                            } else if (parsedData.error && !parsedData.multi_ai_error) {
	                                console.error('SSE error:', parsedData.error);
	                                streamErrorOccurred = true;
	                                if (parsedData.error_code === 'pdf_too_large' || parsedData.pdf_too_large === true) {
	                                    pdfTooLargeError = parsedData;
	                                    if (botMessageParagraph) {
                                        if (window.AurvekEmbed) window.AurvekI18n.bindText(botMessageParagraph, embeddedErrorKey(parsedData));
                                        else botMessageParagraph.textContent = parsedData.error;
	                                    }
	                                    continue;
	                                }
                                    if (parsedData.provider_health) {
                                        setCurrentProviderHealth(parsedData.provider_health);
                                    }
	                                showProviderAwareError(window.AurvekI18n.t('chat.ai_error'), parsedData.error, parsedData);
	                                if (multiAiCarousel?._multiAiApi) {
	                                    multiAiCarousel._multiAiApi.setGlobalError(parsedData.error);
                                } else if (botMessageParagraph) {
                                    const errorEl = document.createElement('span');
                                    if (streamContentReceived && botMessageText.trim()) {
                                        // Keep the answer already streamed; the backend may
                                        // have saved that partial response before this error.
                                        errorEl.className = 'message-stream-warning text-warning d-block mt-2';
                                    } else {
                                        botMessageParagraph.innerHTML = '';
                                        errorEl.classList.add('multi-ai-slide-error');
                                    }
                                    errorEl.setAttribute('role', 'alert');
                                    if (window.AurvekEmbed) window.AurvekI18n.bindText(errorEl, embeddedErrorKey(parsedData));
                                    else errorEl.textContent = parsedData.error;
                                    botMessageParagraph.appendChild(errorEl);
                                }
                            } else if (parsedData.video_content && botMessageParagraph) {
                                streamContentReceived = true;
                                // Handle video content - render as video element
                                try {
                                    const videoData = JSON.parse(parsedData.video_content);
                                    if (videoData[0]?.type === 'video_url') {
                                        const videoObj = videoData[0].video_url;
                                        botMessageParagraph.innerHTML = '';
                                        const videoElement = document.createElement('video');
                                        videoElement.src = window.AurvekEmbed ? window.AurvekEmbed.resourceUrl(videoObj.url) : videoObj.url;
                                        videoElement.controls = true;
                                        videoElement.style.maxWidth = '100%';
                                        videoElement.style.maxHeight = '480px';
                                        videoElement.style.width = 'auto';
                                        videoElement.style.height = 'auto';
                                        videoElement.preload = 'metadata';
                                        if (videoObj.alt) {
                                            videoElement.setAttribute('aria-label', videoObj.alt);
                                            videoElement.title = videoObj.alt;
                                        }
                                        botMessageParagraph.appendChild(videoElement);
                                        botMessageText = '';
                                    }
                                } catch (e) {
                                    console.error('Error parsing video content:', e);
                                }
                                scrollToBottomIfNeeded();
                            } else if (parsedData.searching === true && botMessageParagraph) {
                                // Show a pulsing search indicator while Perplexity searches
                                const indicator = document.createElement('span');
                                indicator.className = 'searching-indicator';
                                indicator.innerHTML = '<i class="fas fa-search"></i> ';
                                const searchLabel = document.createElement('span');
                                window.AurvekI18n.bindText(searchLabel, 'chat.searching_web');
                                indicator.appendChild(searchLabel);
                                botMessageParagraph.innerHTML = '';
                                botMessageParagraph.appendChild(indicator);
                                scrollToBottomIfNeeded();
                            } else if (parsedData.searching === false && botMessageParagraph) {
                                // Remove searching indicator so content streaming starts clean
                                const indicator = botMessageParagraph.querySelector('.searching-indicator');
                                if (indicator) indicator.remove();
                                botMessageText = '';
                            } else if (parsedData.gransabio_verbose && botMessageParagraph) {
                                // GranSabio pipeline progress
                                renderGranSabioStatus(botMessageParagraph, parsedData.gransabio_verbose);
                                scrollToBottomIfNeeded();
                            } else if (parsedData.gransabio_complete && botMessageParagraph) {
                                // GranSabio pipeline complete summary
                                finalizeGranSabioStatus(botMessageParagraph, parsedData.gransabio_complete);
                                scrollToBottomIfNeeded();
                            } else if (parsedData.content && !parsedData.multi_ai && botMessageParagraph) {
                                if (chatPerfTrace && !chatPerfTrace.firstContentSeen) {
                                    chatPerfTrace.firstContentSeen = true;
                                    markChatPerf('client_first_content');
                                }
                                streamContentReceived = true;
                                // Handle replace_last for progress updates
                                if (parsedData.replace_last) {
                                    botMessageText = parsedData.content;
                                } else {
                                    botMessageText += parsedData.content;
                                }

                                renderMarkdownIntoElement(botMessageParagraph, botMessageText);
                                initializeNewImages(botMessageElement);
                                scrollTurnIntoView();
                            } else if (parsedData.message_ids) {
								if (parsedData.message_ids.bot) {
									newMessageId = parsedData.message_ids.bot;
									persistedByServer = true;
								}
                                if (parsedData.message_ids.user) {
                                    newUserMessageId = parsedData.message_ids.user;
                                    persistedByServer = true;
                                }
                                if (parsedData.thread_id) {
                                    resolvedScratchpadThreadId = parsedData.thread_id;
                                }
                                if (parsedData.thread) {
                                    resolvedScratchpadThread = parsedData.thread;
                                }
							} else if (parsedData.type === 'web_search_citations') {
                                streamCitations = parsedData.citations || [];
                            }

                            if (parsedData.application_handoff) {
                                const transfer = parsedData.application_handoff;
                                if (window.AurvekApplication) {
                                    window.AurvekApplication.runtimeHandoff(transfer);
                                } else if (transfer.completed === true &&
                                        Number(transfer.source_conversation_id) === Number(sendConversationId) &&
                                        Number.isSafeInteger(transfer.conversation_id) && transfer.conversation_id > 0) {
                                    window.location.assign(`/chat?conversation_id=${transfer.conversation_id}`);
                                }
                            } else if (parsedData.application_handoff_failed) {
                                if (window.AurvekApplication) {
                                    window.AurvekApplication.runtimeHandoffFailed(parsedData.application_handoff_failed);
                                } else {
                                    NotificationModal.warning(window.AurvekI18n.t('chat.transfer_failed'));
                                }
                            }
                            // Handle extension level change from server
                            if (parsedData.extension_changed && window.extensionSelector) {
                                window.extensionSelector.updateFromSSE(
                                    parsedData.extension_changed,
                                    sendConversationId
                                );
                            }

                        } catch (error) {
                            console.error('Error parsing JSON:', error);
                        }
                    }
                }
                return readStream();
            });
        }

        // Add timestamp and icons to bot message
        let botTimestamp = new Date();
        let localBotTimestamp = botTimestamp.toLocaleString(window.AurvekI18n.locale, {
            year: 'numeric',
            month: 'numeric',
            day: 'numeric',
            hour: '2-digit',
            minute: '2-digit',
            hour12: false,
            timeZone: Intl.DateTimeFormat().resolvedOptions().timeZone
        });
        
        timeSpan.textContent = botTimestamp.toLocaleString(window.AurvekI18n.locale, {
            hour: '2-digit',
            minute: '2-digit',
            hour12: false
        });
        timeSpan.title = localBotTimestamp;

        return readStream().then(() => {
            removeLoadingIndicator();
            document.getElementById('message-text').disabled = false;
            const submitBtnEl = document.querySelector('#form-message button[type="submit"]');
            if (submitBtnEl) submitBtnEl.disabled = false;
            document.getElementById('message-text').focus();
            scrollTurnIntoView(true);

            if (streamSucceeded) {
                isCurrentConversationEmpty = false;
                if (endConversation) {
                    document.getElementById('message-text').disabled = true;
                    document.getElementById('send-button').disabled = true;
                    toggleSendButton(false);
                    document.getElementById('send-button').onclick = null;
                } else {
                    toggleSendButton(false);
                }

                // Update the bot message ID
                if (newMessageId) {
                    updateMessageId(newMessageId, botMessageElement);
                }
                if (newUserMessageId && userMessageElement) {
                    updateMessageId(newUserMessageId, userMessageElement);
                }

                applyCollapsibleCodeBlocks(botMessageElement);

                // Render web search citations if any were collected
                if (streamCitations && streamCitations.length > 0) {
                    const sourcesBlock = buildSourcesBlock(streamCitations);
                    if (sourcesBlock) {
                        const msgContent = botMessageElement.querySelector('.message-content');
                        const msgInfo = msgContent.querySelector('.message-info');
                        msgContent.insertBefore(sourcesBlock, msgInfo);
                    }
                }

                // Multi-AI: reset state after message completes
                if (window.multiAiManager) {
                    window.multiAiManager.afterMessageSent();
                }

                // Move this conversation to the top of the sidebar (normal chats only)
                if (!scratchpadTurn) {
                    moveConversationToTop(sendConversationId);
                } else if (window.AurvekScratchpad) {
                    window.AurvekScratchpad.onTurnCompleted(scratchpadTurn, {
                        threadId: resolvedScratchpadThreadId,
                        thread: resolvedScratchpadThread,
                        userMessageElement,
                        botMessageElement,
                        botText: botMessageText,
                        userText: messageText_raw,
                    });
                }

                // Add event listeners to show/hide icons
                botMessageElement.addEventListener('mouseover', function() {
                    const messageId = this.dataset.messageId;
                    this.querySelectorAll('.fa-volume-up, .fa-bookmark, .fa-copy, .fa-code-branch, .fa-level-up-alt, .fa-reply').forEach(icon => {
                        if (!icon.classList.contains('bookmarked')) {
                            if (icon.classList.contains('fa-bookmark') && !messageId) {
                                icon.style.display = 'none';
                                return;
                            }
                            icon.style.display = 'inline';
                        }
                    });
                });

                botMessageElement.addEventListener('mouseout', function() {
                    this.querySelectorAll('.fa-volume-up, .fa-bookmark, .fa-copy, .fa-code-branch, .fa-level-up-alt, .fa-reply').forEach(icon => {
                        if (!icon.classList.contains('bookmarked')) {
                            icon.style.display = 'none';
                        }
                    });
                });
            } else if (scratchpadTurn && window.AurvekScratchpad) {
                window.AurvekScratchpad.onTurnFailed(scratchpadTurn, null);
            }
        });
    })
    .catch(error => {
        markChatPerf('client_error', { error: error && error.message ? error.message : String(error) });
        finishChatPerf('client_stream_error');
        if (error.uploadFailed) {
            if (error.renderedAttachmentElements) {
                renderedAttachmentElements = error.renderedAttachmentElements;
                uploadedAttachmentRefs = typeof getAttachmentRefsFromUploadElements === 'function'
                    ? getAttachmentRefsFromUploadElements(renderedAttachmentElements)
                    : uploadedAttachmentRefs;
            }
            discardUploadedRefs();
            // Remove the failed attachment echoes and revoke their blob object URLs
            // so a re-send does not stack "Failed" echoes or leak blob URLs.
            if (error.renderedAttachmentElements) {
                error.renderedAttachmentElements.forEach((el) => {
                    if (!el) return;
                    el.querySelectorAll('img[src^="blob:"]').forEach((img) => {
                        URL.revokeObjectURL(img.src);
                    });
                    if (el.parentNode) {
                        el.remove();
                    }
                });
            }
            if (botMessageElement && botMessageElement.parentNode) {
                botMessageElement.remove();
            }
            if (userMessageElement && userMessageElement.parentNode) {
                document.getElementById('message-text').value = messageText_raw;
                userMessageElement.remove();
            }
            restoreOutgoingAnnotations();
            if (scratchpadTurn && window.AurvekScratchpad) {
                window.AurvekScratchpad.onTurnFailed(scratchpadTurn, null);
            }
            removeLoadingIndicator();
            toggleSendButton(false);
            document.getElementById('message-text').disabled = false;
            const submitBtn = document.querySelector('#form-message button[type="submit"]');
            if (submitBtn) submitBtn.disabled = false;
            document.getElementById('message-text').focus();
            document.getElementById('message-text').style.height = 'auto';
            NotificationModal.error(() => window.AurvekI18n.t('chat.upload_failed'),
                window.AurvekEmbed ? () => window.AurvekI18n.t('chat.upload_before_send')
                    : error.message || window.AurvekI18n.t('chat.upload_before_send'));
            return;
        }

        if (error.name === 'AbortError') {
            discardUploadedRefs();
            // Clean up in-progress attachment echoes (and revoke their blob URLs)
            // from the cancelled upload, mirroring the uploadFailed branch.
            if (error.renderedAttachmentElements) {
                error.renderedAttachmentElements.forEach((el) => {
                    if (!el) return;
                    el.querySelectorAll('img[src^="blob:"]').forEach((img) => {
                        URL.revokeObjectURL(img.src);
                    });
                    if (el.parentNode) {
                        el.remove();
                    }
                });
            }
            if (!streamContentReceived && !persistedByServer) {
                const abortedDuringUpload = Boolean(error.renderedAttachmentElements);
                if (userMessageElement && userMessageElement.parentNode && (!hadOutgoingAttachments || abortedDuringUpload)) {
                    const inputEl = document.getElementById('message-text');
                    if (messageText_raw && inputEl && !inputEl.value && conversationIdsMatch(currentConversationId, sendConversationId)) {
                        inputEl.value = messageText_raw;
                    }
                    userMessageElement.remove();
                }
                if (botMessageElement && botMessageElement.parentNode) {
                    botMessageElement.remove();
                }
                restoreOutgoingAnnotations();
            }
            removeLoadingIndicator();
            if (scratchpadTurn && window.AurvekScratchpad) {
                window.AurvekScratchpad.onTurnFailed(scratchpadTurn, null);
            }
            toggleSendButton(false);
            document.getElementById('message-text').disabled = false;
            const submitBtn = document.querySelector('#form-message button[type="submit"]');
            if (submitBtn) submitBtn.disabled = false;
            document.getElementById('message-text').focus();
            return;
        }
        console.error('Stream error:', error);

        if (streamContentReceived || persistedByServer) {
            // Partial content or server persistence confirmed -- keep messages.
            removeLoadingIndicator();
            toggleSendButton(false);
            document.getElementById('message-text').disabled = false;
            const submitBtn = document.querySelector('#form-message button[type="submit"]');
            if (submitBtn) submitBtn.disabled = false;
            document.getElementById('message-text').focus();
            document.getElementById('message-text').style.height = 'auto';
            NotificationModal.warning(() => window.AurvekI18n.t('chat.stream_interrupted'),
                () => window.AurvekI18n.t('chat.stream_partial'));
        } else {
            discardUploadedRefs();
            cleanupFailedStream(userMessageElement, botMessageElement, true);
            if (scratchpadTurn && window.AurvekScratchpad) {
                window.AurvekScratchpad.onTurnFailed(scratchpadTurn, null);
            }
            const hadAttachments = hadOutgoingAttachments;
            if (hadAttachments) {
                showProviderAwareError(window.AurvekI18n.t('chat.message_failed'),
                    attachmentTimeoutMessage);
            } else {
                showProviderAwareError(window.AurvekI18n.t('chat.message_failed'),
                    window.AurvekI18n.t('chat.message_restored'));
            }
        }
    });

    return true;
}

function updateMessageId(messageId, element) {
    if (element) {
        const isBotMessage = element.classList.contains('bot');
        const targetConversationId = element.dataset.conversationId || currentConversationId;
        element.dataset.messageId = messageId;
        const rollbackIcon = element.querySelector('.fa-level-up-alt');
        if (rollbackIcon) {
            rollbackIcon.setAttribute('data-message-id', messageId);
            rollbackIcon.style.display = 'inline';
            rollbackIcon.onclick = function() {
                rollbackConversation(messageId, targetConversationId);
            };
        } else if (isBotMessage) {
        }
        const branchIcon = element.querySelector('.fa-code-branch');
        if (branchIcon) {
            branchIcon.setAttribute('data-message-id', messageId);
            branchIcon.onclick = function() {
                branchConversation(messageId, targetConversationId);
            };
        }
    } else {
    }
}

function getLastMessageId(element = null) {
    return fetch(`/api/conversations/${currentConversationId}/last_message_id`)
        .then(response => response.json())
        .then(data => {
            if (data.message_id) {
                if (element) {
                    updateMessageId(data.message_id, element);
                }
                return data.message_id;
            } else {
                return null;
            }
        })
        .catch(error => {
            console.error('Error fetching last message ID:', error);
            return null;
        });
}

function createAvatar(author) {
    const avatarContainer = document.createElement('div');
    avatarContainer.classList.add('avatar');

    if (author === 'user') {
        if (userProfilePicture) {
            var avatarImg = document.createElement('img');
            avatarImg.src = userProfilePicture;
            avatarImg.alt = username;
            avatarImg.title = username;
            avatarImg.classList.add('avatar-img');
            avatarContainer.appendChild(avatarImg);
        } else {
            var userInitial = username.charAt(0).toUpperCase();
            avatarContainer.textContent = userInitial;
            avatarContainer.title = username;
        }
    } else {
        if (botProfilePicture) {
            var avatarImg = document.createElement('img');
            avatarImg.src = botProfilePicture;
            avatarImg.alt = botname;
            avatarImg.title = botname;
            avatarImg.classList.add('avatar-img');
            avatarContainer.appendChild(avatarImg);
        } else {
            var botInitial = (botname && botname.length > 0) ? botname.charAt(0).toUpperCase() : 'B';
            avatarContainer.textContent = botInitial;
            avatarContainer.title = botname || window.AurvekI18n.t('chat.bot');
        }
    }

    return avatarContainer;
}

function updateActiveChatName(newName) {
    
    // Search for the active chat anywhere (main list or folders)
    const activeChatElement = document.querySelector('.active-chat');
    
    if (activeChatElement) {
        const chatNameSpan = activeChatElement.querySelector('.chat-name');

        if (chatNameSpan) {
            const conversation = activeChatElement._conversationData || {};
            conversation.chat_name = newName;
            activeChatElement._conversationData = conversation;
            renderConversationName(chatNameSpan, conversation, newName);
        } else {
            console.error('Element span.chat-name not found within active chat');
        }
    } else {
        console.error('Active chat element not found');
    }

    // Update chat title at the top
    const chatTitle = document.querySelector('.chatbot-info h4');
    if (chatTitle) {
        const dateOptions = { year: 'numeric', month: 'long', day: 'numeric', hour: '2-digit', minute: '2-digit' };
        const formattedStartDate = new Date(startDate).toLocaleDateString(window.AurvekI18n.locale, dateOptions);
        chatTitle.textContent = `${newName}`;
        window.AurvekI18n.bindAttribute(chatTitle, 'title', 'chat.created', { date: formattedStartDate });
    }
}

const loadedConversationIds = new Set();

function addConversationElement(conversation, chatName, currentConversationId, isNew = false) {
    //console.log(`Adding conversation: ${conversation.id} External: ${conversation.external_platform} Chat Name: ${chatName}`);
    if (conversation.hidden_from_history || conversation.is_incognito) {
        return;
    }
    
    // Ensure we always have a valid name
    chatName = chatName || window.AurvekI18n.t('chat.chat_id', { id: conversation.id });

    // Check if element already exists for this conversation
    const existingElement = document.querySelector(`#sidebar [data-conversation-id="${conversation.id}"]`);
    if (existingElement) {
        // Preserve external state if it already existed
        if (!conversation.external_platform && existingElement.dataset.externalPlatform) {
            conversation.external_platform = existingElement.dataset.externalPlatform;
        }
        if (!Array.isArray(conversation.external_channels) && existingElement.dataset.externalChannels) {
            conversation.external_channels = existingElement.dataset.externalChannels.split(/\s+/).filter(Boolean);
        }
        updateSingleConversation(existingElement, conversation, document.querySelector('#external-chats-container'), document.querySelector('#dynamic-chats-container'));
        return;
    }

    if (loadedConversationIds.has(conversation.id)) {
        return; // Skip if already loaded
    }
    
    loadedConversationIds.add(conversation.id);

    const dynamicChatsContainer = document.querySelector('#dynamic-chats-container');
    const externalChatsContainer = document.querySelector('#external-chats-container');
    const conversationElement = document.createElement('a');
    conversationElement.href = '#';
    conversationElement.classList.add('list-group-item', 'list-group-item-action');
    conversationElement.dataset.conversationId = conversation.id;
    conversationElement.dataset.machine = conversation.machine;
    conversationElement.dataset.llmModel = conversation.llm_model || '';
    if (conversation.llm_id) {
        conversationElement.dataset.llmId = String(conversation.llm_id);
    }
    if (conversation.prompt_id) {
        conversationElement.dataset.promptId = String(conversation.prompt_id);
    }
    conversationElement.dataset.locked = conversation.locked ? 'true' : 'false';
    conversationElement.dataset.webSearchAllowed = conversation.web_search_allowed !== false ? 'true' : 'false';
    conversationElement.dataset.webSearchForced = conversation.web_search_forced === true ? 'true' : 'false';
    conversationElement.dataset.isIncognito = conversation.is_incognito ? 'true' : 'false';
    if (conversation.forced_llm_id) {
        conversationElement.dataset.forcedLlmId = conversation.forced_llm_id;
    }
    if (conversation.hide_llm_name) {
        conversationElement.dataset.hideLlmName = 'true';
    }
    if (conversation.allowed_llms) {
        conversationElement.dataset.allowedLlms = JSON.stringify(conversation.allowed_llms);
    }
    conversationElement.dataset.isPaid = conversation.is_paid ? '1' : '0';
    conversationElement.dataset.lastActivity = conversation.last_activity || '';
    if (conversation.locked) {
        conversationElement.classList.add('conversation-locked');
    }
    const externalChannels = getConversationExternalChannels(conversation);
    if (conversation.external_platform) {
        conversationElement.dataset.externalPlatform = conversation.external_platform;
    }
    conversationElement.dataset.externalChannels = externalChannels.join(' ');
    if (conversation.id === currentConversationId) {
        conversationElement.classList.add('active-chat');
    }
    conversationElement._conversationData = conversation;

    // Create conversation element content
    const nameSpan = document.createElement('span');
    nameSpan.className = 'chat-name';
    renderConversationName(nameSpan, conversation, chatName);
    conversationElement.appendChild(nameSpan);

    const externalDeviceBadge = createExternalDeviceBadge(conversation);
    if (externalDeviceBadge) {
        conversationElement.classList.add('external-device-row');
        conversationElement.appendChild(externalDeviceBadge);
    }

    // Create and add menu
    const chatMenu = createChatMenu(conversation);
    conversationElement.appendChild(chatMenu);

    // Handle conversation addition
    if (conversationHasExternalChannel(conversation)) {
        // Add conversation to external section
        externalChatsContainer.appendChild(conversationElement);
        document.querySelector('.external-section').style.display = 'block';
    } else {
        if (isNew) {
            dynamicChatsContainer.insertBefore(conversationElement, dynamicChatsContainer.firstChild);
        } else {
            dynamicChatsContainer.appendChild(conversationElement);
        }
    }
    setupConversationElementListeners(conversationElement);
}

// Close all open chat context menus and return portaled menus to their original parents
function closeAllChatMenus() {
    document.querySelectorAll('.chat-menu-content').forEach(menu => {
        if (menu.style.display !== 'block' && !menu._originParent) return;
        menu.style.display = 'none';
        menu.classList.remove('menu-above');
        if (menu._originParent) {
            const parentItem = menu._originParent.closest('.list-group-item');
            if (parentItem) parentItem.style.zIndex = '';
            menu._originParent.appendChild(menu);
            menu.style.position = '';
            menu.style.top = '';
            menu.style.right = '';
            menu.style.left = '';
            menu.style.zIndex = '';
            menu._originParent = null;
        } else {
            const parentItem = menu.closest('.list-group-item');
            if (parentItem) parentItem.style.zIndex = '';
        }
    });
}

// One delegated outside-click listener covers every current and future menu.
document.addEventListener('click', (event) => {
    if (!event.target.closest?.('.chat-menu, .chat-menu-content')) {
        closeAllChatMenus();
    }
});

function createChatMenu(conversation) {
    const chatMenu = document.createElement('div');
    chatMenu.classList.add('chat-menu');

    const ellipsisIcon = document.createElement('i');
    ellipsisIcon.classList.add('fas', 'fa-ellipsis-h');
    chatMenu.appendChild(ellipsisIcon);

    const chatMenuContent = document.createElement('div');
    chatMenuContent.classList.add('chat-menu-content');
    chatMenu.appendChild(chatMenuContent);

    // Rename option
    const renameLink = createMenuLink('fa-edit', window.AurvekI18n.t('chat.rename'), () => renameConversation(conversation.id));
    chatMenuContent.appendChild(renameLink);

    // Download as MP3 option
    const downloadAudioLink = createMenuLink('fa-music', window.AurvekI18n.t('chat.download_mp3'), () => downloadAudio(conversation.id));
    chatMenuContent.appendChild(downloadAudioLink);

    // Download as PDF option
    const downloadPdfLink = createMenuLink('fa-download', window.AurvekI18n.t('chat.download_pdf'), () => downloadPDF(conversation.id));
    chatMenuContent.appendChild(downloadPdfLink);

    // Delete option
    const deleteLink = createMenuLink('fa-trash-alt', window.AurvekI18n.t('chat.delete'), () => deleteConversation(conversation.id), 'text-danger');
    chatMenuContent.appendChild(deleteLink);

    // Lock/Unlock option (admin only)
    if (typeof isAdmin !== 'undefined' && isAdmin) {
        const isLocked = conversation.locked;
        const lockIcon = isLocked ? 'fa-lock-open' : 'fa-lock';
        const lockText = isLocked ? window.AurvekI18n.t('chat.unlock') : window.AurvekI18n.t('chat.lock');
        const lockLink = createMenuLink(lockIcon, lockText, () => toggleLockConversation(conversation.id, !isLocked));
        chatMenuContent.appendChild(lockLink);
    }

    // Add separator
    const separator = document.createElement('div');
    separator.classList.add('menu-separator');
    chatMenuContent.appendChild(separator);

    // WhatsApp option
    const whatsappLink = createPlatformLink('whatsapp', conversation);
    chatMenuContent.appendChild(whatsappLink);

    // Telegram option
    const telegramLink = createPlatformLink('telegram', conversation);
    chatMenuContent.appendChild(telegramLink);

    if (!(typeof admin_view !== 'undefined' && admin_view) &&
        !isConversationIncognitoData(conversation) &&
        (!conversation.locked || conversationUsesPlatform(conversation, 'phone'))) {
        chatMenuContent.appendChild(createPhoneCallsMenuLink(conversation));
    }

    if (!conversationHasMessagingChannel(conversation)) {
        const externalAccessLink = createMenuLink('fa-plug', window.AurvekI18n.t('chat.external_access'), () => openExternalAccessModal(conversation.id));
        chatMenuContent.appendChild(externalAccessLink);
    }

    // Click handler for the chat-menu-content div
    chatMenu.addEventListener('click', (e) => {
        e.stopPropagation();

        const isCurrentlyOpen = chatMenuContent.style.display === 'block';

        closeAllChatMenus();

        if (!isCurrentlyOpen) {
            const buttonRect = chatMenu.getBoundingClientRect();

            // Portal to body to escape all overflow clipping containers
            chatMenuContent._originParent = chatMenu;
            document.body.appendChild(chatMenuContent);

            chatMenuContent.style.position = 'fixed';
            chatMenuContent.style.right = (window.innerWidth - buttonRect.right) + 'px';
            chatMenuContent.style.left = 'auto';
            chatMenuContent.style.top = (buttonRect.bottom + 2) + 'px';
            chatMenuContent.style.zIndex = '9999';
            chatMenuContent.style.display = 'block';

            // Lazy-load platform mode checkmarks on first menu open
            chatMenuContent.querySelectorAll('.platform-menu-container').forEach(container => {
                if (container._platformLazyLoad && !container._platformLazyLoad.loaded) {
                    const { conversationId, platform, voiceModeLink, textModeLink } = container._platformLazyLoad;
                    loadCurrentPlatformMode(conversationId, platform, voiceModeLink, textModeLink)
                        .then(success => {
                            if (success) container._platformLazyLoad.loaded = true;
                        });
                }
            });

            const parentItem = chatMenu.closest('.list-group-item');
            if (parentItem) parentItem.style.zIndex = '10';

            // Check if menu overflows viewport bottom
            const menuRect = chatMenuContent.getBoundingClientRect();
            if (menuRect.bottom > window.innerHeight) {
                chatMenuContent.style.top = (buttonRect.top - menuRect.height - 2) + 'px';
                chatMenuContent.classList.add('menu-above');
            } else {
                chatMenuContent.classList.remove('menu-above');
            }

            // Close on sidebar scroll so the menu doesn't float detached
            const listGroup = chatMenu.closest('.list-group');
            if (listGroup) {
                listGroup.addEventListener('scroll', closeAllChatMenus, { once: true });
            }
        }
    });

    // Close menu when clicking a menu item; stop propagation to prevent parent handlers
    chatMenuContent.addEventListener('click', (e) => {
        if (e.target.closest('a')) {
            closeAllChatMenus();
        }
        e.stopPropagation();
    });

    return chatMenu;
}

const renameConversation = withSession(function(conversationId) {
    // Close menu immediately
    closeAllChatMenus();

    const conversationElement = document.querySelector(`.list-group-item[data-conversation-id="${conversationId}"]`);
    const nameSpan = conversationElement?.querySelector('.chat-name');
    if (!nameSpan) return;
    const currentName = nameSpan.textContent.trim();

    // Create an input to edit the name
    const input = document.createElement('input');
    input.type = 'text';
    input.value = currentName;
    input.classList.add('rename-input');
    input.setAttribute('aria-label', window.AurvekI18n.t('chat.rename'));
    input.maxLength = 256; // Limit to 256 characters

    // Replace the span with the input
    nameSpan.replaceWith(input);
    input.focus();
    input.select();

    // Clean up all rename listeners and restore span
    function exitRenameMode() {
        document.removeEventListener('click', onClickOutside);
        input.replaceWith(nameSpan);
    }

    // Function to save new name
    async function saveNewName() {
        if (input.readOnly) return;
        const newName = input.value.trim().substring(0, 256); // Ensure maximum 256 characters
        if (newName && newName !== currentName) {
            input.readOnly = true;
            try {
                const response = await secureFetch(`/api/conversations/${conversationId}/rename`, {
                    method: 'POST',
                    headers: {
                        'Content-Type': 'application/json',
                    },
                    body: JSON.stringify({ new_name: newName }),
                });

                if (response.ok) {
                    const conversation = conversationElement._conversationData || {};
                    conversation.chat_name = newName;
                    conversationElement._conversationData = conversation;
                    renderConversationName(nameSpan, conversation, newName);
                    exitRenameMode();
                    if (conversationIdsMatch(currentConversationId, conversationId)) {
                        updateActiveChatName(newName);
                    }
                    return;
                } else {
                    console.error('Error renaming conversation');
                }
            } catch (error) {
                console.error('Error sending rename request:', error);
            }
        }
        exitRenameMode();
    }

    input.addEventListener('keydown', (e) => {
        // Escape in the main chat stops generation or removes an attachment.
        // Keep editing keys local, including Enter while composing Japanese.
        e.stopPropagation();
        if (e.isComposing || e.keyCode === 229) return;
        const selectAll = e.key === 'ArrowUp' && e.altKey && !e.ctrlKey && !e.metaKey && !e.shiftKey;
        if (!selectAll && e.key !== 'Enter' && e.key !== 'Escape') return;
        e.preventDefault();
        if (selectAll) input.select();
        else if (e.key === 'Enter') saveNewName();
        else if (!input.readOnly) exitRenameMode();
    });

    // Handle the event of clicking outside the input
    function onClickOutside(e) {
        if (e.target !== input && !input.contains(e.target)) {
            saveNewName();
        }
    }
    document.addEventListener('click', onClickOutside);

    // Prevent the click inside the input from propagating the event
    input.addEventListener('click', (e) => {
        e.stopPropagation();
    });
});

function createMenuLink(iconClass, text, onClick, additionalClass = '') {
    const link = document.createElement('a');
    link.href = '#';
    link.classList.add('menu-link');
    if (additionalClass) link.classList.add(additionalClass);
    link.innerHTML = `<i class="fas ${iconClass}"></i> ${escapeHTML(text)}`;
    link.addEventListener('click', (e) => {
        e.preventDefault();
        e.stopPropagation();
        onClick();
    });
    return link;
}

function getExternalPlatformIcon(platform) {
    switch (platform.toLowerCase()) {
        case 'whatsapp':
            return 'fab fa-whatsapp';
        case 'telegram':
            return 'fab fa-telegram';
        case 'phone':
            return 'fas fa-phone';
        default:
            return 'fas fa-external-link-alt';
    }
}

const EXTERNAL_CHANNEL_ORDER = ['whatsapp', 'telegram', 'phone'];

function getConversationExternalChannels(conversation) {
    const requested = Array.isArray(conversation?.external_channels)
        ? conversation.external_channels
        : [];
    const channels = new Set(
        requested.filter(channel => EXTERNAL_CHANNEL_ORDER.includes(channel))
    );
    if (conversation?.external_platform &&
        EXTERNAL_CHANNEL_ORDER.includes(conversation.external_platform)) {
        channels.add(conversation.external_platform);
    }
    if (conversation?.phone_binding) channels.add('phone');
    return EXTERNAL_CHANNEL_ORDER.filter(channel => channels.has(channel));
}

function conversationHasExternalChannel(conversation) {
    return getConversationExternalChannels(conversation).length > 0;
}

function conversationHasMessagingChannel(conversation) {
    const channels = getConversationExternalChannels(conversation);
    return channels.includes('whatsapp') || channels.includes('telegram');
}

function conversationUsesPlatform(conversation, platform) {
    return getConversationExternalChannels(conversation).includes(platform);
}

function createConversationChannelBadges(conversation) {
    const channels = getConversationExternalChannels(conversation);
    if (!channels.length) return null;
    const badges = document.createElement('span');
    badges.className = 'conversation-channel-badges';
    channels.forEach(channel => {
        const icon = document.createElement('i');
        getExternalPlatformIcon(channel).split(/\s+/).forEach(className => {
            if (className) icon.classList.add(className);
        });
        const channelName = channel === 'phone'
            ? window.AurvekI18n.t('chat.phone')
            : channel.charAt(0).toUpperCase() + channel.slice(1);
        icon.title = channel === 'phone' && conversation.phone_binding?.display_name
            ? `${channelName}: ${conversation.phone_binding.display_name}`
            : channelName;
        icon.setAttribute('aria-label', icon.title);
        badges.appendChild(icon);
    });
    return badges;
}

function renderConversationName(nameElement, conversation, chatName) {
    nameElement.replaceChildren();
    const badges = createConversationChannelBadges(conversation);
    if (badges) nameElement.appendChild(badges);
    if (conversation.locked) {
        const lockedIcon = document.createElement('i');
        lockedIcon.className = 'fas fa-comment-slash';
        window.AurvekI18n.bindAttribute(lockedIcon, 'title', 'chat.locked');
        nameElement.appendChild(lockedIcon);
    }
    nameElement.appendChild(document.createTextNode(chatName));
}

async function openPhoneCallsForConversation(conversation, assignment = false) {
    if (!conversation || !window.AurvekPhoneCall?.open) return;
    if (!conversationIdsMatch(currentConversationId, conversation.id)) {
        await continueConversation(
            conversation.id,
            conversation.chat_name || window.AurvekI18n.t('chat.chat_id', { id: conversation.id }),
            conversation.machine,
            false,
            null,
            conversation
        );
    }
    if (conversationIdsMatch(currentConversationId, conversation.id)) {
        if (assignment && typeof window.AurvekPhoneCall.openForAssignment === 'function') {
            await window.AurvekPhoneCall.openForAssignment();
        } else {
            await window.AurvekPhoneCall.open();
        }
    }
}

function createPhoneCallsMenuLink(conversation) {
    const assignedToPhone = conversationUsesPlatform(conversation, 'phone');
    const label = assignedToPhone
        ? window.AurvekI18n.t('chat.manage_phone')
        : window.AurvekI18n.t('chat.use_phone');
    return createMenuLink('fa-phone', label, () => {
        closeAllChatMenus();
        void openPhoneCallsForConversation(conversation, !assignedToPhone).catch(error => {
            console.error('Could not open phone call controls:', error);
            NotificationModal.error(() => window.AurvekI18n.t('chat.phone_calls'), () => window.AurvekI18n.t('chat.phone_controls_error'));
        });
    });
}

window.getConversationExternalChannels = getConversationExternalChannels;
window.conversationHasExternalChannel = conversationHasExternalChannel;
window.createConversationChannelBadges = createConversationChannelBadges;
window.openPhoneCallsForConversation = openPhoneCallsForConversation;

function getConversationExternalBindings(conversation) {
    if (!conversation || conversationHasMessagingChannel(conversation)) {
        return null;
    }
    const bindings = conversation.external_bindings;
    if (!bindings || typeof bindings !== 'object') {
        return null;
    }
    return bindings;
}

function createExternalDeviceBadge(conversation) {
    const bindings = getConversationExternalBindings(conversation);
    const count = bindings ? parseInt(bindings.effective_count || 0, 10) : 0;
    if (!count || count < 1) {
        return null;
    }

    const badge = document.createElement('button');
    badge.type = 'button';
    badge.className = 'external-device-badge';
    window.AurvekI18n.bindAttribute(badge, 'title', 'chat.external_count', { count });
    window.AurvekI18n.bindAttribute(badge, 'aria-label', 'chat.external_access');
    badge.innerHTML = `<i class="fas fa-microchip"></i><span>${count}</span>`;
    badge.addEventListener('click', (event) => {
        event.preventDefault();
        event.stopPropagation();
        openExternalAccessModal(conversation.id);
    });
    return badge;
}

function ensureExternalAccessStyles() {
    if (document.getElementById('external-access-styles')) {
        return;
    }
    const style = document.createElement('style');
    style.id = 'external-access-styles';
    style.textContent = `
        .external-device-row {
            display: flex !important;
            align-items: center;
            gap: 0.35rem;
        }
        .external-device-row .chat-name {
            min-width: 0;
            flex: 1 1 auto;
            overflow: hidden;
            text-overflow: ellipsis;
            white-space: nowrap;
        }
        .external-device-badge {
            display: inline-flex;
            align-items: center;
            justify-content: center;
            gap: 0.25rem;
            min-width: 2.15rem;
            height: 1.45rem;
            margin-left: auto;
            border: 1px solid var(--border-color, rgba(128, 128, 128, 0.35));
            border-radius: 999px;
            background: var(--input-bg, rgba(128, 128, 128, 0.12));
            color: inherit;
            font-size: 0.78rem;
            line-height: 1;
            cursor: pointer;
        }
        .external-device-badge:hover {
            background: var(--hover-bg, rgba(128, 128, 128, 0.22));
        }
        .external-device-badge i {
            font-size: 0.78rem;
        }
        .external-access-list {
            display: grid;
            gap: 0.5rem;
        }
        .external-access-option {
            display: flex;
            align-items: flex-start;
            gap: 0.65rem;
            padding: 0.65rem 0;
            border-bottom: 1px solid var(--border-color, rgba(128, 128, 128, 0.25));
        }
        .external-access-option:last-child {
            border-bottom: 0;
        }
        .external-access-icon {
            width: 1.25rem;
            text-align: center;
            opacity: 0.85;
            margin-top: 0.15rem;
        }
        .external-access-title {
            display: block;
            font-weight: 600;
        }
        .external-access-meta {
            display: block;
            font-size: 0.82rem;
            opacity: 0.78;
        }
        .external-access-section-title {
            font-size: 0.8rem;
            font-weight: 700;
            letter-spacing: 0;
            text-transform: uppercase;
            opacity: 0.72;
            margin: 0.8rem 0 0.35rem;
        }
        .external-access-empty {
            display: flex;
            flex-direction: column;
            gap: 0.65rem;
            align-items: flex-start;
            padding: 0.5rem 0;
        }
    `;
    document.head.appendChild(style);
}

function ensureExternalAccessModal() {
    ensureExternalAccessStyles();
    let modal = document.getElementById('externalAccessModal');
    if (modal) {
        return modal;
    }
    modal = document.createElement('div');
    modal.className = 'modal fade';
    modal.id = 'externalAccessModal';
    modal.tabIndex = -1;
    modal.setAttribute('aria-labelledby', 'externalAccessModalLabel');
    modal.setAttribute('aria-hidden', 'true');
    modal.innerHTML = `
        <div class="modal-dialog modal-dialog-centered">
            <div class="modal-content">
                <div class="modal-header">
                    <h5 class="modal-title" id="externalAccessModalLabel">${escapeHTML(window.AurvekI18n.t('chat.external_access'))}</h5>
                    <button type="button" class="btn-close" data-bs-dismiss="modal" aria-label="${escapeHTML(window.AurvekI18n.t('chat.close'))}"></button>
                </div>
                <div class="modal-body" id="externalAccessModalBody"></div>
                <div class="modal-footer">
                    <button type="button" class="btn btn-secondary" data-bs-dismiss="modal">${escapeHTML(window.AurvekI18n.t('chat.cancel'))}</button>
                    <button type="button" class="btn btn-primary" id="externalAccessSaveBtn">${escapeHTML(window.AurvekI18n.t('chat.save'))}</button>
                </div>
            </div>
        </div>
    `;
    document.body.appendChild(modal);
    modal.querySelector('#externalAccessSaveBtn').addEventListener('click', () => saveExternalAccessBindings());
    return modal;
}

function externalAccessIcon(iconClass, fallbackClass) {
    const icon = document.createElement('i');
    (iconClass || fallbackClass).split(/\s+/).filter(Boolean).forEach(className => icon.classList.add(className));
    icon.classList.add('external-access-icon');
    return icon;
}

function createExternalAccessOption(kind, item) {
    const label = document.createElement('label');
    label.className = 'external-access-option';

    const input = document.createElement('input');
    input.type = 'checkbox';
    input.className = 'form-check-input';
    input.value = item.id;
    input.dataset.kind = kind;
    input.checked = !!item.assigned;
    label.appendChild(input);

    label.appendChild(externalAccessIcon(item.icon_class, kind === 'device' ? 'fas fa-microchip' : 'fas fa-layer-group'));

    const content = document.createElement('span');
    const title = document.createElement('span');
    title.className = 'external-access-title';
    title.textContent = kind === 'device' ? item.display_name : item.name;
    content.appendChild(title);

    const metaParts = [];
    if (kind === 'device') {
        metaParts.push(item.slug);
        metaParts.push(item.device_type);
        if (!item.enabled) {
            metaParts.push(window.AurvekI18n.t('chat.disabled_label'));
        }
    } else {
        metaParts.push(item.slug);
        metaParts.push(window.AurvekI18n.t('chat.member_count', { count: Number(item.member_count || 0) }));
    }
    if (item.bound_conversation_id && !item.assigned && item.bound_conversation_name) {
        metaParts.push(window.AurvekI18n.t('chat.currently', { name: item.bound_conversation_name }));
    }

    const meta = document.createElement('span');
    meta.className = 'external-access-meta';
    meta.textContent = metaParts.filter(Boolean).join(' · ');
    content.appendChild(meta);
    label.appendChild(content);
    return label;
}

function appendExternalAccessSection(body, titleText, items, kind) {
    if (!items || items.length === 0) {
        return;
    }
    const title = document.createElement('div');
    title.className = 'external-access-section-title';
    title.textContent = titleText;
    body.appendChild(title);

    const list = document.createElement('div');
    list.className = 'external-access-list';
    items.forEach(item => list.appendChild(createExternalAccessOption(kind, item)));
    body.appendChild(list);
}

function renderExternalAccessModal(data) {
    const modal = ensureExternalAccessModal();
    modal.dataset.conversationId = data.conversation_id;
    const body = modal.querySelector('#externalAccessModalBody');
    const saveButton = modal.querySelector('#externalAccessSaveBtn');
    body.innerHTML = '';

    if (data.external_platform) {
        const message = document.createElement('p');
        window.AurvekI18n.bindText(message, 'chat.external_unsupported');
        body.appendChild(message);
        saveButton.style.display = 'none';
        return modal;
    }

    const devices = Array.isArray(data.devices) ? data.devices : [];
    const groups = Array.isArray(data.groups) ? data.groups : [];
    if (devices.length === 0 && groups.length === 0) {
        const empty = document.createElement('div');
        empty.className = 'external-access-empty';
        const text = document.createElement('span');
        window.AurvekI18n.bindText(text, 'chat.external_no_devices');
        const link = document.createElement('a');
        link.href = '/admin/devices';
        window.AurvekI18n.bindText(link, 'chat.open_devices');
        empty.appendChild(text);
        empty.appendChild(link);
        body.appendChild(empty);
        saveButton.style.display = 'none';
        return modal;
    }

    const summary = data.external_bindings || {};
    const summaryLine = document.createElement('p');
    summaryLine.className = 'external-access-meta';
    window.AurvekI18n.bindText(summaryLine, 'chat.effective_count', { count: Number(summary.effective_count || 0) });
    body.appendChild(summaryLine);

    appendExternalAccessSection(body, window.AurvekI18n.t('chat.devices'), devices, 'device');
    appendExternalAccessSection(body, window.AurvekI18n.t('chat.groups'), groups, 'group');
    saveButton.style.display = '';
    return modal;
}

const openExternalAccessModal = withSession(async function(conversationId) {
    try {
        const response = await secureFetch(`/api/conversations/${conversationId}/external-bindings`);
        if (!response) return;
        const data = await response.json();
        if (!response.ok || !data.success) {
            NotificationModal.error(() => window.AurvekI18n.t('chat.external_access'), data.message || window.AurvekI18n.t('chat.external_load_error'));
            return;
        }
        const modal = renderExternalAccessModal(data);
        bootstrap.Modal.getOrCreateInstance(modal).show();
    } catch (error) {
        console.error('External access load failed:', error);
        NotificationModal.error(() => window.AurvekI18n.t('chat.external_access'), () => window.AurvekI18n.t('chat.external_load_error'));
    }
});

const saveExternalAccessBindings = withSession(async function() {
    const modal = ensureExternalAccessModal();
    const conversationId = modal.dataset.conversationId;
    const body = modal.querySelector('#externalAccessModalBody');
    const deviceIds = Array.from(body.querySelectorAll('input[data-kind="device"]:checked')).map(input => parseInt(input.value, 10));
    const groupIds = Array.from(body.querySelectorAll('input[data-kind="group"]:checked')).map(input => parseInt(input.value, 10));

    try {
        const response = await secureFetch(`/api/conversations/${conversationId}/external-bindings`, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
            },
            body: JSON.stringify({
                device_ids: deviceIds,
                group_ids: groupIds,
            }),
        });
        if (!response) return;
        const data = await response.json();
        if (!response.ok || !data.success) {
            NotificationModal.error(() => window.AurvekI18n.t('chat.external_access'), data.message || window.AurvekI18n.t('chat.external_save_error'));
            return;
        }
        updateConversationExternalBindings(conversationId, data);
        bootstrap.Modal.getOrCreateInstance(modal).hide();
        NotificationModal.toast(window.AurvekI18n.t('chat.external_updated'), 'success');
    } catch (error) {
        console.error('External access save failed:', error);
        NotificationModal.error(() => window.AurvekI18n.t('chat.external_access'), () => window.AurvekI18n.t('chat.external_save_error'));
    }
});

function updateConversationExternalBindings(conversationId, data) {
    const externalChatsContainer = document.querySelector('#external-chats-container');
    const dynamicChatsContainer = document.querySelector('#dynamic-chats-container');
    const affected = data.affected_conversations && typeof data.affected_conversations === 'object'
        ? data.affected_conversations
        : {};
    const affectedIds = new Set(Object.keys(affected));
    affectedIds.add(String(conversationId));

    affectedIds.forEach((affectedId) => {
        const updatedBindings = String(affectedId) === String(conversationId)
            ? data.external_bindings || affected[affectedId] || null
            : affected[affectedId] || null;
        document.querySelectorAll(
            `#dynamic-chats-container [data-conversation-id="${affectedId}"], ` +
            `#external-chats-container [data-conversation-id="${affectedId}"]`
        ).forEach(element => {
            const currentData = element._conversationData || {
                id: parseInt(affectedId, 10),
                chat_name: element.querySelector('.chat-name')?.textContent?.trim() || window.AurvekI18n.t('chat.chat_id', { id: affectedId }),
            };
            currentData.external_bindings = updatedBindings;
            currentData.external_platform = String(affectedId) === String(conversationId)
                ? data.external_platform || currentData.external_platform || element.dataset.externalPlatform || null
                : currentData.external_platform || element.dataset.externalPlatform || null;
            updateSingleConversation(element, currentData, externalChatsContainer, dynamicChatsContainer);
        });
        updateFolderConversationExternalBindings(affectedId, updatedBindings);
    });
    sortDynamicChats();
}

function updateFolderConversationExternalBindings(conversationId, externalBindings) {
    document.querySelectorAll(`.folder-chat-item[data-conversation-id="${conversationId}"]`).forEach(element => {
        const currentData = element._conversationData || {
            id: parseInt(conversationId, 10),
            chat_name: element.querySelector('.chat-name')?.textContent?.trim() || window.AurvekI18n.t('chat.chat_id', { id: conversationId }),
        };
        currentData.external_bindings = externalBindings;
        element._conversationData = currentData;
        element.querySelectorAll('.external-device-badge').forEach(badge => badge.remove());
        const badge = createExternalDeviceBadge(currentData);
        if (badge) {
            element.classList.add('external-device-row');
            const chatContent = element.querySelector('.chat-content-container');
            const chatMenu = element.querySelector('.chat-menu');
            if (chatContent && chatMenu) {
                chatContent.insertBefore(badge, chatMenu);
            }
        } else {
            element.classList.remove('external-device-row');
        }
    });
}

function createPlatformLink(platform, conversation) {
    const isAssigned = conversationUsesPlatform(conversation, platform);
    const icon = platform === 'whatsapp' ? 'fa-whatsapp' : 'fa-telegram';
    const platformName = platform.charAt(0).toUpperCase() + platform.slice(1);

    if (isAssigned) {
        // Create platform submenu container (works for both WhatsApp and Telegram)
        const container = document.createElement('div');
        container.className = 'platform-menu-container';

        // Main platform option (remove)
        const mainLink = document.createElement('a');
        mainLink.href = '#';
        mainLink.classList.add('platform-link');
        mainLink.innerHTML = `<i class="fab ${icon}"></i> ${escapeHTML(window.AurvekI18n.t('chat.remove_platform', { platform: platformName }))}`;
        mainLink.addEventListener('click', function(e) {
            e.stopPropagation();
            closeAllChatMenus();
            toggleExternalPlatform(conversation.id, platform, isAssigned);
        });

        // Mode separator
        const modeSeparator = document.createElement('div');
        modeSeparator.classList.add('menu-separator');

        // Voice mode option
        const voiceModeLink = document.createElement('a');
        voiceModeLink.href = '#';
        voiceModeLink.classList.add('platform-link', 'platform-mode-option');
        voiceModeLink.innerHTML = `<i class="fas fa-microphone"></i> <span class="mode-text">${escapeHTML(window.AurvekI18n.t('chat.voice_mode'))}</span> <span class="mode-check" style="display: none;">✓</span>`;
        voiceModeLink.addEventListener('click', function(e) {
            e.stopPropagation();
            closeAllChatMenus();
            changePlatformMode(conversation.id, platform, 'voice');
        });

        // Text mode option
        const textModeLink = document.createElement('a');
        textModeLink.href = '#';
        textModeLink.classList.add('platform-link', 'platform-mode-option');
        textModeLink.innerHTML = `<i class="fas fa-keyboard"></i> <span class="mode-text">${escapeHTML(window.AurvekI18n.t('chat.text_mode'))}</span> <span class="mode-check" style="display: none;">✓</span>`;
        textModeLink.addEventListener('click', function(e) {
            e.stopPropagation();
            closeAllChatMenus();
            changePlatformMode(conversation.id, platform, 'text');
        });

        container.appendChild(mainLink);
        container.appendChild(modeSeparator);
        container.appendChild(voiceModeLink);
        container.appendChild(textModeLink);

        // Store references for lazy loading when menu opens
        container._platformLazyLoad = {
            conversationId: conversation.id,
            platform: platform,
            voiceModeLink: voiceModeLink,
            textModeLink: textModeLink,
            loaded: false
        };

        return container;
    } else {
        const link = document.createElement('a');
        link.href = '#';
        link.classList.add('platform-link');
        link.innerHTML = `<i class="fab ${icon}"></i> ${escapeHTML(window.AurvekI18n.t('chat.use_platform', { platform: platformName }))}`;
        link.addEventListener('click', function(e) {
            e.stopPropagation();
            closeAllChatMenus();
            toggleExternalPlatform(conversation.id, platform, isAssigned);
        });
        return link;
    }
}

const messagingChannelMutationGenerations = {
    whatsapp: 0,
    telegram: 0
};

function mergeVisibleConversationChannel(conversation, mutatedPlatform) {
    const visible = visibleConversationCardData(conversation.id);
    if (!visible) return conversation;
    const visibleChannels = new Set(getConversationExternalChannels(visible));
    const responseChannels = new Set(getConversationExternalChannels(conversation));
    if (responseChannels.has(mutatedPlatform)) {
        visibleChannels.add(mutatedPlatform);
    } else {
        visibleChannels.delete(mutatedPlatform);
    }
    const externalChannels = EXTERNAL_CHANNEL_ORDER.filter(
        channel => visibleChannels.has(channel)
    );
    return {
        ...conversation,
        external_platform: externalChannels.find(
            channel => channel === 'whatsapp' || channel === 'telegram'
        ) || null,
        external_channels: externalChannels,
        phone_binding: visible.phone_binding || null
    };
}

const toggleExternalPlatform = withSession(function(conversationId, platform, isAssigned) {
    const action = isAssigned ? 'remove' : 'add';
    const visibleCount = getVisibleConversationsCount();
    const mutationGeneration = (messagingChannelMutationGenerations[platform] || 0) + 1;
    messagingChannelMutationGenerations[platform] = mutationGeneration;
    secureFetch(`/api/conversations/${conversationId}/external-platform`, {
        method: 'POST',
        headers: {
            'Content-Type': 'application/json',
        },
        body: JSON.stringify({ platform, action, visible_count: visibleCount })
    })
    .then(response => response.json())
    .then(data => {
        if (mutationGeneration !== messagingChannelMutationGenerations[platform]) return;
        if (data.success) {
            data.updatedConversations = data.updatedConversations.map(
                conversation => mergeVisibleConversationChannel(conversation, platform)
            );
            const updatedConversation = data.updatedConversations.find(
                conv => conv.id === parseInt(conversationId)
            );

            if (updatedConversation) {
                updateConversationElement(conversationId, updatedConversation, data.updatedConversations);
            } else {
                const externalChatsContainer = document.querySelector('#external-chats-container');
                const dynamicChatsContainer = document.querySelector('#dynamic-chats-container');

                document.querySelectorAll(`#sidebar .list-group-item[data-conversation-id="${conversationId}"]`).forEach(el => el.remove());

                data.updatedConversations.forEach(conv => {
                    const existingElement = document.querySelector(`#sidebar .list-group-item[data-conversation-id="${conv.id}"]`);
                    if (existingElement) {
                        updateSingleConversation(existingElement, conv, externalChatsContainer, dynamicChatsContainer);
                    } else {
                        const newElement = document.createElement('a');
                        updateSingleConversation(newElement, conv, externalChatsContainer, dynamicChatsContainer);
                    }
                });

                sortDynamicChats();
                updateExternalSection();
            }
        } else if (data.error === 'no_phone_number') {
            showPhoneRequiredModal(platform);
        } else if (data.message) {
            NotificationModal.error(() => window.AurvekI18n.t('chat.assignment_error'), data.message);
        } else {
            console.error('Error updating external platform:', data.error);
        }
    })
    .catch(error => {
        console.error('Error:', error);
        NotificationModal.error(() => window.AurvekI18n.t('chat.assignment_error'), () => window.AurvekI18n.t('chat.assignment_update_error'));
    });
});

function updateConversationElement(conversationId, updatedConversation, allConversations) {
    const externalChatsContainer = document.querySelector('#external-chats-container');
    const dynamicChatsContainer = document.querySelector('#dynamic-chats-container');

    // First, remove all existing sidebar instances of updated conversation
    document.querySelectorAll(`#sidebar .list-group-item[data-conversation-id="${conversationId}"]`).forEach(el => el.remove());

    // Then, update or create conversation element
    const element = document.createElement('a');
    const rendered = updateSingleConversation(
        element,
        updatedConversation,
        externalChatsContainer,
        dynamicChatsContainer
    );

    // Update other conversations if necessary
    allConversations.forEach(conv => {
        if (conv.id !== conversationId) {
            const existingElement = document.querySelector(`#sidebar .list-group-item[data-conversation-id="${conv.id}"]`);
            if (existingElement) {
                updateSingleConversation(existingElement, conv, externalChatsContainer, dynamicChatsContainer);
            } else {
                const newElement = document.createElement('a');
                updateSingleConversation(newElement, conv, externalChatsContainer, dynamicChatsContainer);
            }
        }
    });

    if (!rendered) {
        sortDynamicChats();
        updateExternalSection();
        return;
    }

    if (conversationHasExternalChannel(updatedConversation)) {
        // Move to external section (without clearing other platform conversations)
        externalChatsContainer.appendChild(element);
        document.querySelector('.external-section').style.display = 'block';
    } else {
        // Move to dynamic container if not external
        dynamicChatsContainer.appendChild(element);
    }
    // Sort conversations in dynamic container
    sortDynamicChats();

    // Hide external section if empty
    if (externalChatsContainer.children.length === 0) {
        document.querySelector('.external-section').style.display = 'none';
    } else {
        document.querySelector('.external-section').style.display = 'block';
    }
}

function getVisibleConversationsCount() {
    const externalCount = document.querySelector('#external-chats-container').children.length;
    const dynamicCount = document.querySelector('#dynamic-chats-container').children.length;
    return externalCount + dynamicCount;
}

function sortDynamicChats() {
    const container = document.getElementById('dynamic-chats-container');
    const elements = Array.from(container.children);
    elements.sort((a, b) => {
        const actA = a.dataset.lastActivity || '';
        const actB = b.dataset.lastActivity || '';
        if (actA !== actB) return actB.localeCompare(actA);
        return parseInt(b.dataset.conversationId) - parseInt(a.dataset.conversationId);
    });
    elements.forEach(el => container.appendChild(el));
}

function updateSingleConversation(element, conversationData, externalContainer, dynamicContainer) {
    if (conversationData.hidden_from_history || conversationData.is_incognito) {
        if (element instanceof HTMLElement) {
            element.remove();
        }
        return;
    }
    // Ensure we always have a valid name
    const chatName = conversationData.chat_name || `Chat ${conversationData.id}`;
    let targetContainer;

    if (conversationHasExternalChannel(conversationData)) {
        targetContainer = externalContainer;
    } else if (Number(conversationData.folder_id) > 0) {
        if (element instanceof HTMLElement && element.classList.contains('folder-chat-item')) {
            return false;
        }
        if (element instanceof HTMLElement) element.remove();
        loadedConversationIds.delete(Number(conversationData.id));
        const folderId = Number(conversationData.folder_id);
        const folderContainer = document.getElementById(`folder-chats-${folderId}`);
        if (folderContainer && folderContainer.style.display !== 'none' &&
            typeof loadFolderChats === 'function' &&
            folderContainer.dataset.channelRefreshPending !== 'true') {
            folderContainer.dataset.channelRefreshPending = 'true';
            Promise.resolve(loadFolderChats(folderId)).finally(() => {
                delete folderContainer.dataset.channelRefreshPending;
            });
        }
        return false;
    } else {
        targetContainer = dynamicContainer;
    }

    // Update existing element or create a new one
    if (!(element instanceof HTMLElement)) {
        element = document.createElement('a');
    }
    const wasActive = element.classList.contains('active-chat');
    element.href = '#';
    element.className = 'list-group-item list-group-item-action';
    if (wasActive) {
        element.classList.add('active-chat');
    }
    element.dataset.conversationId = conversationData.id;
    element.dataset.lastActivity = conversationData.last_activity || '';
    element.dataset.machine = conversationData.machine || 'undefined';
    element.dataset.llmModel = conversationData.llm_model || '';
    if (conversationData.llm_id) {
        element.dataset.llmId = String(conversationData.llm_id);
    } else {
        delete element.dataset.llmId;
    }
    if (conversationData.prompt_id) {
        element.dataset.promptId = String(conversationData.prompt_id);
    } else {
        delete element.dataset.promptId;
    }
    element.dataset.locked = conversationData.locked ? 'true' : 'false';
    element.dataset.webSearchAllowed = conversationData.web_search_allowed !== false ? 'true' : 'false';
    element.dataset.webSearchForced = conversationData.web_search_forced === true ? 'true' : 'false';
    element.dataset.isIncognito = conversationData.is_incognito ? 'true' : 'false';
    element.dataset.isPaid = conversationData.is_paid ? '1' : '0';
    if (conversationData.locked) {
        element.classList.add('conversation-locked');
    }
    if (conversationData.forced_llm_id) {
        element.dataset.forcedLlmId = conversationData.forced_llm_id;
    } else {
        delete element.dataset.forcedLlmId;
    }
    if (conversationData.hide_llm_name) {
        element.dataset.hideLlmName = 'true';
    } else {
        delete element.dataset.hideLlmName;
    }
    if (conversationData.allowed_llms) {
        element.dataset.allowedLlms = JSON.stringify(conversationData.allowed_llms);
    } else {
        delete element.dataset.allowedLlms;
    }
    element._conversationData = conversationData;
    if (conversationData.external_platform) {
        element.dataset.externalPlatform = conversationData.external_platform;
    } else {
        delete element.dataset.externalPlatform;
    }
    element.dataset.externalChannels = getConversationExternalChannels(conversationData).join(' ');

    // Wrap name in .chat-name span (matches addConversationElement structure)
    const nameSpan = document.createElement('span');
    nameSpan.className = 'chat-name';
    renderConversationName(nameSpan, conversationData, chatName);
    delete element.dataset.folderMenuEnhanced;
    element.innerHTML = '';
    element.appendChild(nameSpan);

    const externalDeviceBadge = createExternalDeviceBadge(conversationData);
    if (externalDeviceBadge) {
        element.classList.add('external-device-row');
        element.appendChild(externalDeviceBadge);
    } else {
        element.classList.remove('external-device-row');
    }

    const chatMenu = createChatMenu(conversationData);
    element.appendChild(chatMenu);

    if (element.parentElement !== targetContainer) {
        if (targetContainer === externalContainer) {
            externalContainer.appendChild(element);
        } else {
            dynamicContainer.appendChild(element); 
        }
    } else if (!element.parentElement) {
        targetContainer.appendChild(element);
    }

    setupConversationElementListeners(element);
    return true;
}

function setupConversationElementListeners(element) {
    element.removeEventListener('click', conversationClickHandler);
    element.addEventListener('click', conversationClickHandler);
}

function conversationClickHandler(e) {
    if (!e.target.closest('.chat-menu') && !e.target.closest('.external-device-badge')) {
        var conversationId = this.getAttribute('data-conversation-id');
        var chatNameElement = this.querySelector('.chat-name');
        var chatName = chatNameElement ? chatNameElement.textContent.trim() : window.AurvekI18n.t('chat.chat_id', { id: conversationId });
        var machine = this.getAttribute('data-machine');
        
        if (conversationId) {
            if (typeof ws !== 'undefined' && ws && ws.readyState === WebSocket.OPEN) {
                stopAudioAndCloseWebSocket();
            }
            
            // Remove active-chat class from ALL chats everywhere
            document.querySelectorAll('.active-chat').forEach(el => {
                el.classList.remove('active-chat');
            });
            
            // Add active-chat class to this element
            this.classList.add('active-chat');
            
            // Update global selectedChat variable
            window.selectedChat = this;
            document.getElementById('my-bookmarks-btn')?.classList.remove('active-bookmarks');
            
            continueConversation(conversationId, chatName, machine);
        }
    }
}

function getPlatformFromElement(element) {
    const whatsappIcon = element.querySelector('.fa-whatsapp');
    const telegramIcon = element.querySelector('.fa-telegram');
    if (whatsappIcon) return 'whatsapp';
    if (telegramIcon) return 'telegram';
    return null;
}

function deactivateChat() {
    window.AurvekAnnotations?.clearPending?.();
    // Hide the input box and buttons
    document.getElementById('message-input-container').style.display = 'none';
    
    // Add translucent layer over chat-window
    const chatWindow = document.getElementById('window-chat');
    let overlay = document.getElementById('chat-overlay');
    if (!overlay) {
        overlay = document.createElement('div');
        overlay.id = 'chat-overlay';
        chatWindow.appendChild(overlay);
    }
    overlay.style.display = 'block';

    // Update global state
    beginConversationViewTransition();
    currentConversationId = null;
    notifyConversationChannelControls();
}

function removeOverlay() {
    const overlay = document.getElementById('chat-overlay');
    if (overlay) {
        overlay.style.display = 'none';
    }
    document.getElementById('message-input-container').style.display = 'flex';
}


function removeConversationElement(conversationId) {
    const conversationElement = document.querySelector(`[data-conversation-id="${conversationId}"]`);
    if (conversationElement) {
        conversationElement.remove();
    }
}

function moveConversationToTop(conversationId) {
    const element = document.querySelector(`[data-conversation-id="${conversationId}"]`);
    if (!element) return;
    const container = element.parentElement;
    if (container && container.firstChild !== element) {
        container.insertBefore(element, container.firstChild);
        // Update the data attribute to current time
        element.dataset.lastActivity = new Date().toISOString();
    }
}

function loadConversations(loadMore = false, isInit = false) {
    if (window.AurvekEmbed && !isInit) return Promise.resolve();
    if (allConversationsLoaded && !isInit) return Promise.resolve();
    if (isLoadingConversations && !isInit) return Promise.resolve();
    isLoadingConversations = true;

    // Use embedded data on initial load (avoids HTTP request)
    if (isInit && !loadMore && typeof embeddedInitialConversations !== 'undefined' && embeddedInitialConversations !== null) {
        const conversations = embeddedInitialConversations;
        embeddedInitialConversations = null; // Clear to avoid reuse
        return processConversations(conversations, loadMore, isInit)
            .finally(() => { isLoadingConversations = false; });
    }

    var url = `/api/conversations?user_id=${user_id}&limit=${limit}`;
    if (oldestLoadedActivity !== null && oldestLoadedId !== null) {
        url += `&before_activity=${encodeURIComponent(oldestLoadedActivity)}&before_id=${oldestLoadedId}`;
    }

    // By default, only load conversations not in folders (loose conversations)
    // folder_id parameter when null/undefined will return conversations not in folders
    // This ensures the main chat list only shows loose conversations

    return fetch(url)
        .then(response => response.json())
        .then(conversations => processConversations(conversations, loadMore, isInit))
        .catch(error => {
            console.error('Error loading conversations:', error);
            enableInputControls();
            document.getElementById('loading-indicator').style.display = 'none';
        })
        .finally(() => { isLoadingConversations = false; });
}

function processConversations(conversations, loadMore, isInit) {
    const shouldRestoreScratchpad = Boolean(
        isInit &&
        window.__restoreScratchpadOnInit &&
        window.AurvekScratchpad &&
        typeof window.AurvekScratchpad.open === 'function' &&
        !window.AurvekEmbed &&
        !(typeof admin_view !== 'undefined' && admin_view)
    );

    if (conversations.length === 0) {
        allConversationsLoaded = true;
        document.getElementById('load-more-button').style.display = 'none';
        if (shouldRestoreScratchpad) {
            window.__restoreScratchpadOnInit = false;
            return window.AurvekScratchpad.open();
        }
        if (isInit) {
            return startNewConversation();
        }
        return Promise.resolve();
    }

    conversations.forEach(conversation => {
        addConversationElement(
            conversation,
            conversation.chat_name,
            shouldRestoreScratchpad ? null : currentConversationId
        );
    });

    const normalConversations = conversations.filter(
        conversation => !conversationHasExternalChannel(conversation)
    );

    // Update pagination cursor from the last non-external conversation in this batch
    // (the oldest by activity, since the API returns newest-first)
    for (let i = conversations.length - 1; i >= 0; i--) {
        const conv = conversations[i];
        if (!conversationHasExternalChannel(conv)) {
            oldestLoadedActivity = conv.last_activity || null;
            oldestLoadedId = conv.id;
            break;
        }
    }

    if (normalConversations.length < limit) {
        allConversationsLoaded = true;
        document.getElementById('load-more-button').style.display = 'none';
    } else {
        document.getElementById('load-more-button').style.display = 'block';
    }

    if (loadMore && conversations.length > 0) {
        const firstNewElement = document.querySelector(`[data-conversation-id="${conversations[0].id}"]`);
        if (firstNewElement) {
            firstNewElement.scrollIntoView({ behavior: 'smooth' });
        }
    }

    if (shouldRestoreScratchpad) {
        window.__restoreScratchpadOnInit = false;
        return window.AurvekScratchpad.open();
    }

    if (isInit && currentConversationId !== null) {
        const existingConversation = conversations.find(
            conv => conversationIdsMatch(conv.id, currentConversationId)
        );
        if (existingConversation) {
            return continueConversation(currentConversationId, existingConversation.chat_name, existingConversation.machine, isInit, null, existingConversation);
        } else {
            // Load the most recent conversation instead of creating a new one
            if (conversations && conversations.length > 0) {
                const mostRecent = conversations[0]; // Conversations are ordered by date
                return continueConversation(mostRecent.id, mostRecent.chat_name, mostRecent.machine, isInit, null, mostRecent);
            }
            // Only create new chat if there are no conversations at all
            return startNewConversation();
        }
    }

    return Promise.resolve();
}

function loadMoreConversations() {
    loadConversations(true);
}

function continueConversation(
    conversationId,
    chatName,
    machine,
    isInit = false,
    targetMessageId = null,
    conversationData = null,
    requestedGeneration = null
) {
    // Check if this conversation is already loaded (compare with current conversation ID)
    if (currentConversationId &&
        currentConversationId.toString() === conversationId.toString() &&
        !isInit && !targetMessageId) {
        return Promise.resolve();
    }

    const viewGeneration = requestedGeneration === null
        ? beginConversationViewTransition()
        : requestedGeneration;
    if (viewGeneration !== conversationViewGeneration) {
        return Promise.resolve();
    }

    if (currentConversationIncognito &&
        currentConversationId &&
        currentConversationId.toString() !== conversationId.toString()) {
        return maybeCloseCurrentIncognitoBeforeLeaving().then(canContinue => {
            if (!canContinue) {
                if (viewGeneration === conversationViewGeneration) {
                    enableInputControls();
                }
                return Promise.resolve();
            }
            if (viewGeneration !== conversationViewGeneration) {
                return Promise.resolve();
            }
            return continueConversation(
                conversationId,
                chatName,
                machine,
                isInit,
                targetMessageId,
                conversationData,
                viewGeneration
            );
        });
    }

    removeOverlay();
    window.AurvekAnnotations?.clearPending?.();
    if (window.AurvekScratchpad && window.AurvekScratchpad.isActive()) {
        window.AurvekScratchpad.exitMode();
    }
    if (window.ChatWarmup && typeof window.ChatWarmup.resetForConversation === 'function') {
        window.ChatWarmup.resetForConversation(conversationId);
    }

    // Same conversation but jumping to a specific message: reset state and reload
    if (currentConversationId &&
        currentConversationId.toString() === conversationId.toString() &&
        targetMessageId) {
        oldestLoadedMessageId = null;
        allMessagesLoaded = false;
        processedMessageIds.clear();
        document.getElementById('chat-messages-container').innerHTML = '';
        return loadMessages(conversationId, false, targetMessageId, 0, viewGeneration);
    }

    const selectedChat = conversationIdsMatch(
        window.selectedChat?.dataset?.conversationId,
        conversationId
    )
        ? window.selectedChat
        : document.querySelector(`[data-conversation-id="${conversationId}"]`);

    hideScrollNavButtons();
    oldestLoadedMessageId = null;
    allMessagesLoaded = false;
    processedMessageIds.clear();
    currentConversationId = conversationId;
    const isIncognitoConversation = isConversationIncognitoData(conversationData, selectedChat);
    if (window.AurvekEmbed) {
        // A frame is bound by its bootstrap. Never restore another tab's chat.
    } else if (isIncognitoConversation) {
        localStorage.removeItem('activeConversationId');
    } else {
        localStorage.setItem('activeConversationId', conversationId);
    }
    setIncognitoUiState(isIncognitoConversation);
    if (typeof window.syncElevenLabsVoiceAvailability === 'function') {
        void window.syncElevenLabsVoiceAvailability();
    }
    const dateOptions = { year: 'numeric', month: 'long', day: 'numeric', hour: '2-digit', minute: '2-digit' };
    const formattedStartDate = new Date(startDate).toLocaleDateString(window.AurvekI18n.locale, dateOptions);

    // Extract only chat name, ignoring menu
    let chatTitleText = window.AurvekI18n.t('chat.new_chat');
    if (selectedChat && selectedChat.firstChild) {
        chatTitleText = selectedChat.firstChild.textContent.trim();
    } else if (chatName) {
        chatTitleText = chatName;
    }
    document.querySelector('.chatbot-info h4').textContent = `${chatTitleText}`;
    
    // Deactivate all chats and My Bookmarks
    document.querySelectorAll('.list-group-item-action').forEach(function(item) {
        item.classList.remove('active-chat', 'previously-active-chat', 'active-bookmarks');
    });

    // Activate the selected chat
    if (selectedChat) {
        selectedChat.classList.add('active-chat');
    }
    // Clear previous conversation DOM so stale messages cannot be annotated while loading
    const prevMessagesContainer = document.getElementById('chat-messages-container');
    if (prevMessagesContainer) prevMessagesContainer.innerHTML = '';
    // Disable input controls before loading messages
    disableInputControls();

    return new Promise((resolve) => {
        loadMessages(conversationId, false, targetMessageId, 0, viewGeneration).then(loadResult => {
            if (!loadResult ||
                !isCurrentConversationView(conversationId, viewGeneration)) {
                resolve();
                return;
            }

            setupInfiniteScroll(conversationId, viewGeneration);

            // Show and correctly configure the input box and other chat-related elements
            const messageInputContainer = document.getElementById('message-input-container');
            messageInputContainer.style.display = 'flex';
            messageInputContainer.style.justifyContent = 'center';

            const formMessage = document.getElementById('form-message');
            formMessage.style.display = 'flex';
            formMessage.style.justifyContent = 'center';
            formMessage.style.width = '100%';
            formMessage.style.maxWidth = '48rem';

            const messageText = document.getElementById('message-text');
            messageText.focus();

            if (typeof window.closeSidebar === 'function') {
                window.closeSidebar();
            }

            // Get llm_model from conversation element or passed data
            const llmModel = selectedChat?.dataset?.llmModel || conversationData?.llm_model || null;
            const rawLlmId = selectedChat?.dataset?.llmId || conversationData?.llm_id || null;
            const llmId = rawLlmId ? parseInt(rawLlmId, 10) : null;
            updateChatHeader(conversationId, chatTitleText, llmModel, llmId, viewGeneration);

            // Apply model restrictions from conversation data
            const forcedLlmId = selectedChat?.dataset?.forcedLlmId || conversationData?.forced_llm_id || null;
            const hideLlmName = selectedChat?.dataset?.hideLlmName === 'true' || conversationData?.hide_llm_name === true;
            let allowedLlms = null;
            if (selectedChat?.dataset?.allowedLlms) {
                try { allowedLlms = JSON.parse(selectedChat.dataset.allowedLlms); } catch(e) {}
            } else if (conversationData?.allowed_llms) {
                allowedLlms = conversationData.allowed_llms;
            }
            if (window.modelSelector) {
                window.modelSelector.applyRestrictions(
                    forcedLlmId ? parseInt(forcedLlmId) : null,
                    hideLlmName,
                    allowedLlms
                );
            }

            // Update Multi-AI state on conversation change
            if (window.multiAiManager) {
                window.multiAiManager.onConversationChange();
                window.multiAiManager.updateVisibility();
            }

            // Initialize extension selector from conversation data
            if (conversationData && conversationData.extensions_enabled && window.extensionSelector) {
                window.extensionSelector.init(
                    conversationData.extensions,
                    conversationData.active_extension,
                    conversationData.extensions_free_selection
                );
            } else if (window.extensionSelector) {
                window.extensionSelector.hide();
            }

            // Check if conversation is locked (from DOM element or passed data)
            isCurrentConversationLocked = selectedChat?.dataset?.locked === 'true' || conversationData?.locked === true;
            const lockedBanner = document.getElementById('locked-conversation-banner');

            if (isCurrentConversationLocked) {
                // Show locked banner and disable input (but not loading indicator)
                if (lockedBanner) lockedBanner.style.display = 'flex';
                window.AurvekI18n.bindAttribute(messageText, 'placeholder', 'chat.locked');
                messageText.disabled = true;
                document.querySelector('#form-message button[type="submit"]').disabled = true;
                document.getElementById('loading-indicator').style.display = 'none';
            } else {
                // Hide locked banner and enable input
                if (lockedBanner) lockedBanner.style.display = 'none';
                enableInputControls();
                window.AurvekI18n.bindAttribute(messageText, 'placeholder', 'chat.type_message');
                messageText.disabled = false;
            }
            notifyConversationChannelControls();

            // Balance-based input visibility (runs after locked check). A linked
            // GPTSub model is an owned credential, like BYOK, but paid prompt
            // creator markup still requires the minimum Aurvek balance.
            if (!isCurrentConversationLocked &&
                typeof window.updateConversationBalanceAvailability === 'function') {
                const isPaid = conversationData != null
                    ? !!conversationData.is_paid
                    : (selectedChat?.dataset?.isPaid === '1');
                window.updateConversationBalanceAvailability(isPaid);
            }

            // Initialize web search toggle control with data from conversation element or passed data
            let webSearchAllowedByPrompt = null;
            if (selectedChat?.dataset?.webSearchAllowed !== undefined) {
                webSearchAllowedByPrompt = selectedChat.dataset.webSearchAllowed === 'true';
            } else if (conversationData?.web_search_allowed !== undefined) {
                webSearchAllowedByPrompt = conversationData.web_search_allowed;
            }
            let webSearchForcedByPrompt = false;
            if (selectedChat?.dataset?.webSearchForced !== undefined) {
                webSearchForcedByPrompt = selectedChat.dataset.webSearchForced === 'true';
            } else if (conversationData?.web_search_forced !== undefined) {
                webSearchForcedByPrompt = conversationData.web_search_forced;
            }
            initWebSearchControl(conversationId, webSearchAllowedByPrompt, webSearchForcedByPrompt);

            resolve();
        });
    });
}

function isMyBookmarksView() {
    return currentChatView === 'bookmarks';
}

function updateChatHeader(
    conversationId,
    chatName,
    llmModel = null,
    llmId = null,
    viewGeneration = conversationViewGeneration
) {
    if (!isCurrentConversationView(conversationId, viewGeneration)) {
        return;
    }
    const chatTitle = document.getElementById('chat-title');
    const chatModel = document.getElementById('chat-model');
    const chatTitleAvatar = document.getElementById('chat-title-avatar');
    const dateOptions = { year: 'numeric', month: 'long', day: 'numeric', hour: '2-digit', minute: '2-digit' };
    const formattedStartDate = new Date(startDate).toLocaleDateString(window.AurvekI18n.locale, dateOptions);

    chatTitleAvatar.innerHTML = ''; // Clear the container
    const botAvatar = createAvatar('bot');
    botAvatar.removeAttribute('title');
    botAvatar.querySelector('img')?.removeAttribute('title');
    chatTitleAvatar.appendChild(botAvatar);

    chatTitleAvatar.style.display = 'block';

    // Restore model selector visibility (hidden in bookmarks view)
    const modelSelectorContainer = document.querySelector('.model-selector-container');
    if (modelSelectorContainer) modelSelectorContainer.style.display = '';

    // Set clean title (without date or prompt)
    chatTitle.textContent = chatName || window.AurvekI18n.t('chat.new_chat');
    chatTitle.title = window.AurvekI18n.t('chat.created', { date: formattedStartDate }); // Show date on hover

    // Use provided model or fetch from API as fallback
    const parsedHeaderLlmId = parseInt(llmId, 10);
    if (llmModel && Number.isInteger(parsedHeaderLlmId) && parsedHeaderLlmId > 0) {
        const modelData = (window.availableModels || []).find(
            model => Number(model.id) === Number(llmId)
        );
        const displayName = modelData?.display_name || llmModel;
        chatModel.textContent = (window.modelSelector && window.modelSelector.hideLlmName) ? window.AurvekI18n.t('chat.ai') : displayName;
        if (window.modelSelector) {
            window.modelSelector.updateCurrentModel(llmModel, llmId);
        }
    } else {
        // Fallback: fetch from API (for new conversations without cached data)
        window.conversationModelIdentityUnknown = true;
        const detailsIdentityRevision = window.modelSelector?.identityRevision || 0;
        const detailsConversationRevision = window.modelSelector
            ?.getConversationIdentityRevision(conversationId) || 0;
        if (conversationDetailsController) {
            conversationDetailsController.abort();
        }
        const detailsController = new AbortController();
        conversationDetailsController = detailsController;
        fetch(`/api/conversations/${conversationId}/details`, {
            signal: detailsController.signal
        })
            .then(response => {
                if (!isCurrentConversationView(conversationId, viewGeneration)) {
                    return null;
                }
                return response.json();
            })
            .then(data => {
                if (!data || !isCurrentConversationView(conversationId, viewGeneration)) {
                    return;
                }
                const modelInfo = data.model || window.AurvekI18n.t('chat.unknown_model');
                const modelData = (window.availableModels || []).find(
                    model => Number(model.id) === Number(data.llm_id)
                );
                const modelIdentityStillCurrent = !window.modelSelector ||
                    ((window.modelSelector.identityRevision || 0) ===
                        detailsIdentityRevision &&
                    window.modelSelector.getConversationIdentityRevision(
                        conversationId
                    ) === detailsConversationRevision);

                // A model PATCH may have committed while this GET was in
                // flight. Apply restrictions from the response below, but
                // never let its older identity overwrite the committed model.
                if (modelIdentityStillCurrent) {
                    chatModel.textContent = modelData?.display_name || modelInfo;
                }
                if (window.modelSelector && modelIdentityStillCurrent) {
                    window.modelSelector.updateCurrentModel(modelInfo, data.llm_id);
                    setCurrentModelAvailability(data.llm_enabled, data.llm_id);
                }

                // Apply restrictions from conversation details
                if (window.modelSelector) {
                    window.modelSelector.applyRestrictions(
                        data.forced_llm_id || null,
                        data.hide_llm_name || false,
                        data.allowed_llms || null
                    );
                    if (window.modelSelector.hideLlmName) {
                        window.AurvekI18n.bindText(chatModel, 'chat.ai');
                    }
                }

                // Update Multi-AI state on conversation change (API fallback path)
                if (window.multiAiManager) {
                    window.multiAiManager.onConversationChange();
                    window.multiAiManager.updateVisibility();
                }
            })
            .catch(error => {
                if (error.name === 'AbortError' ||
                    !isCurrentConversationView(conversationId, viewGeneration)) {
                    return;
                }
                console.error('Error fetching conversation details:', error);
                chatModel.textContent = '';
            })
            .finally(() => {
                if (conversationDetailsController === detailsController) {
                    conversationDetailsController = null;
                }
            });
    }
}



function convertToLocalTime(utcTimestamp) {
    
    const timestamp = String(utcTimestamp).replace(' ', 'T');
    const date = new Date(/[zZ]$|[+-]\d{2}:?\d{2}$/.test(timestamp) ? timestamp : timestamp + 'Z');

    const localTimeString = date.toLocaleString(window.AurvekI18n.locale, {
        year: 'numeric',
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
        hour12: false,
        timeZone: Intl.DateTimeFormat().resolvedOptions().timeZone
    });
    
    const formattedTime = localTimeString;
    
    return {
        originalUtc: utcTimestamp,
        localTime: formattedTime
    };
}

function processMessage(
    message,
    container,
    prepend = false,
    processedIds = processedMessageIds
) {
    if (processedIds.has(message.id)) return;
    const timestamps = convertToLocalTime(message.date);
    let messageObj;
    const phoneMetadata = message.phone_call_id ? {
        phone_provenance: {
            phone_call_id: String(message.phone_call_id),
            origin_channel: String(message.provenance?.origin_channel || message.channel || 'phone'),
            participant: message.participant || null,
            interrupted: Boolean(message.interrupted),
            played_ms: message.played_ms ?? null,
            delivery_state: message.delivery_state || null,
            turn_id: message.provenance?.turn_id || null,
            audio: message.provenance?.audio &&
                typeof message.provenance.audio === 'object'
                ? message.provenance.audio
                : null,
            timestamps: message.phone_timestamps || null
        }
    } : {};
    const channelMetadata = message.channel_provenance &&
        typeof message.channel_provenance === 'object'
        ? { channel_provenance: message.channel_provenance }
        : {};
    const elevenLabsVoiceMetadata = message.elevenlabs_voice &&
        typeof message.elevenlabs_voice === 'object'
        ? { elevenlabs_voice: message.elevenlabs_voice }
        : {};
    const userRowAnnotations = Array.isArray(message.annotations) && message.annotations.length > 0
        ? message.annotations
        : null;
    const messageMetadata = {
        original_audio_url: message.original_audio_url,
        original_audio_label: message.original_audio_label,
        is_scratchpad: Boolean(message.is_scratchpad),
        ...(Array.isArray(message.referenced_annotations) && message.referenced_annotations.length > 0
            ? { referenced_annotations: message.referenced_annotations }
            : {}),
        ...phoneMetadata,
        ...channelMetadata,
        ...elevenLabsVoiceMetadata
    };

    // Capture spans have no ASR-aligned message body. The server supplies this
    // label and the scoped voice URL after checking voice + STT/TTS access.
    if (message.original_audio_is_capture && message.original_audio_url) {
        addMessage(message.type, null, { timestamp: timestamps, isNewMessage: false }, false, {
            type: 'text', text: message.original_audio_label, ...messageMetadata,
            is_bookmarked: message.is_bookmarked, conversation_id: message.conversation_id
        }, prepend, container, message.id, message.citations);
        processedIds.add(message.id);
        return;
    }

    try {
        const parsedMessage = JSON.parse(message.message);
        if (
            parsedMessage &&
            typeof parsedMessage === 'object' &&
            !Array.isArray(parsedMessage) &&
            parsedMessage.multi_ai === true &&
            Array.isArray(parsedMessage.responses)
        ) {
            messageObj = {
                type: 'multi_ai',
                responses: parsedMessage.responses,
                is_bookmarked: message.is_bookmarked,
                conversation_id: message.conversation_id,
                ...messageMetadata
            };

            addMessage(
                message.type,
                null,
                { timestamp: timestamps, isNewMessage: false },
                false,
                messageObj,
                prepend,
                container,
                message.id,
                message.citations
            );
            processedIds.add(message.id);
            return;
        }

        if (Array.isArray(parsedMessage)) {
            if (parsedMessage.length === 0 && userRowAnnotations) {
                addMessage(
                    message.type,
                    null,
                    { timestamp: timestamps, isNewMessage: false },
                    false,
                    {
                        type: 'text',
                        text: '',
                        annotations: userRowAnnotations,
                        is_bookmarked: message.is_bookmarked,
                        conversation_id: message.conversation_id,
                        ...messageMetadata
                    },
                    prepend,
                    container,
                    message.id,
                    message.citations
                );
                processedIds.add(message.id);
                return;
            }
            const firstTextIdx = parsedMessage.findIndex(item => item && item.type === 'text');
            const annotationsOwnerIdx = firstTextIdx !== -1 ? firstTextIdx : 0;
            parsedMessage.forEach((item, itemIdx) => {
                const itemAnnotations = (userRowAnnotations && itemIdx === annotationsOwnerIdx)
                    ? { annotations: userRowAnnotations }
                    : {};
                if (item.type === 'text') {
                    messageObj = {
                        type: 'text',
                        text: String(item.text),
                        is_bookmarked: message.is_bookmarked,
                        conversation_id: message.conversation_id,
                        ...messageMetadata
                    };
                } else if (item.type === 'image_url') {
                    messageObj = {
                        type: 'image_url',
                        url: item.image_url.url,
                        fullsize_url: item.image_url.fullsize_url,
                        attachment_ref: item.image_url.attachment_ref,
                        alt: item.image_url.alt,
                        is_bookmarked: message.is_bookmarked,
                        conversation_id: message.conversation_id,
                        ...messageMetadata
                    };
                } else if (item.type === 'video_url') {
                    messageObj = {
                        type: 'video_url',
                        url: item.video_url.url,
                        alt: item.video_url.alt,
                        mime_type: item.video_url.mime_type,
                        poster: item.video_url.poster,
                        is_bookmarked: message.is_bookmarked,
                        conversation_id: message.conversation_id,
                        ...messageMetadata
                    };
                } else if (item.type === 'document_url') {
                    messageObj = {
                        type: 'document_url',
                        attachment_ref: item.document_url.attachment_ref,
                        url: item.document_url.url,
                        filename: item.document_url.filename || 'document.pdf',
                        pages: item.document_url.pages || 0,
                        is_bookmarked: message.is_bookmarked,
                        conversation_id: message.conversation_id,
                        ...messageMetadata
                    };
                } else if (item.type === 'text_file') {
                    messageObj = {
                        type: 'text_file',
                        url: item.text_file.url,
                        attachment_ref: item.text_file.attachment_ref,
                        filename: item.text_file.filename,
                        lines: item.text_file.lines,
                        is_bookmarked: message.is_bookmarked,
                        conversation_id: message.conversation_id,
                        ...messageMetadata
                    };
                } else if (item.type === 'image' && item.source.type === 'base64') {
                    messageObj = {
                        type: 'image_url',
                        url: item.source.data,
                        fullsize_url: item.source.data,
                        is_bookmarked: message.is_bookmarked,
                        conversation_id: message.conversation_id,
                        ...messageMetadata
                    };
                }

                if (messageObj && itemAnnotations.annotations) {
                    messageObj.annotations = itemAnnotations.annotations;
                }
                addMessage(
                    message.type,
                    null,
                    { timestamp: timestamps, isNewMessage: false },
                    false,
                    messageObj,
                    prepend,
                    container,
                    message.id,
                    message.citations
                );
            });
        } else {
            messageObj = {
                type: 'text',
                text: String(parsedMessage),
                is_bookmarked: message.is_bookmarked,
                conversation_id: message.conversation_id,
                ...(userRowAnnotations ? { annotations: userRowAnnotations } : {}),
                ...messageMetadata
            };
            addMessage(
                message.type,
                null,
                { timestamp: timestamps, isNewMessage: false },
                false,
                messageObj,
                prepend,
                container,
                message.id,
                message.citations
            );
        }
    } catch (e) {
        messageObj = {
            type: 'text',
            text: String(message.message),
            is_bookmarked: message.is_bookmarked,
            conversation_id: message.conversation_id,
            ...(userRowAnnotations ? { annotations: userRowAnnotations } : {}),
            ...messageMetadata
        };
        addMessage(
            message.type,
            null,
            { timestamp: timestamps, isNewMessage: false },
            false,
            messageObj,
            prepend,
            container,
            message.id,
            message.citations
        );
    }

    // Mark the message as processed
    processedIds.add(message.id);
}

async function loadMessages(
    conversationId,
    prepend = false,
    targetMessageId = null,
    attempt = 0,
    viewGeneration = conversationViewGeneration
) {
    if (!isCurrentConversationView(conversationId, viewGeneration) ||
        isLoading || allMessagesLoaded) {
        return null;
    }

    const requestController = new AbortController();
    const modelIdentityRevision =
        window.modelSelector?.getConversationIdentityRevision?.(conversationId) ?? 0;
    const loadState = {
        conversationId,
        generation: viewGeneration,
        controller: requestController
    };
    activeMessageLoad = loadState;
    currentAbortController = requestController;
    isLoading = true;
    disableInputControls();

    const chatWindow = document.getElementById('chat-window');
    const chatMessagesContainer = document.getElementById('chat-messages-container');
    let recurse = false;

    try {
        let url = `/api/conversations/${conversationId}/messages?limit=${limitMessage}`;
        if (oldestLoadedMessageId !== null && prepend) {
            url += `&before_id=${oldestLoadedMessageId}`;
        }

        const response = await secureFetch(url, {
            signal: requestController.signal
        });
        if (!response ||
            activeMessageLoad !== loadState ||
            !isCurrentConversationView(conversationId, viewGeneration)) {
            return null;
        }
        if (!response.ok) {
            throw new Error('Network response was not ok');
        }

        const data = await response.json();
        if (activeMessageLoad !== loadState ||
            !isCurrentConversationView(conversationId, viewGeneration)) {
            return null;
        }

        const messages = Array.isArray(data.messages) ? data.messages : [];
        const conversationInfo = data.conversation_info || {};
        if (conversationInfo.is_scratchpad === true && window.AurvekScratchpad && !window.AurvekEmbed) {
            releaseActiveMessageLoad(loadState, true);
            void window.AurvekScratchpad.open({ aroundMessageId: targetMessageId || null });
            return null;
        }
        window.applicationConversation = conversationInfo.application
            ? {id: conversationId, application: conversationInfo.application} : null;
        followBackgroundUpdates(conversationId, messages);
        setCurrentModelAvailability(conversationInfo.llm_enabled, conversationInfo.llm_id);
        setIncognitoUiState(isConversationIncognitoData(conversationInfo));
        // The header can still show the previous chat's model during navigation.
        // Only a committed model change since this request makes its health stale.
        if (modelIdentityRevision === (
            window.modelSelector?.getConversationIdentityRevision?.(conversationId) ?? 0
        )) {
            setCurrentProviderHealth(conversationInfo.provider_health || null);
        }
        allMessagesLoaded = !data.has_more;

        if (!prepend) {
            window.AurvekAnnotations?.dismissPopovers?.();
            chatMessagesContainer.innerHTML = '';
        }

        const tempDiv = document.createElement('div');
        botname = conversationInfo.prompt_name;
        promptDescription = conversationInfo.prompt_description;
        botProfilePicture = conversationInfo.bot_profile_picture || '';
        botProfilePicture128 = conversationInfo.bot_profile_picture_128 || botProfilePicture;
        botProfilePictureFullsize = conversationInfo.bot_profile_picture_fullsize ||
            botProfilePicture128 || botProfilePicture;

        const sidebarEl = document.querySelector(`[data-conversation-id="${conversationId}"]`);
        if (sidebarEl) {
            sidebarEl.dataset.isPaid = conversationInfo.is_paid ? '1' : '0';
        }

        if (conversationInfo.extensions_enabled && window.extensionSelector) {
            window.extensionSelector.init(
                conversationInfo.extensions,
                conversationInfo.active_extension,
                conversationInfo.extensions_free_selection
            );
        } else if (window.extensionSelector) {
            window.extensionSelector.hide();
        }

        let targetMessageFound = false;
        messages.forEach(message => {
            processMessage(message, tempDiv, prepend);
            if (targetMessageId && message.id === targetMessageId) {
                targetMessageFound = true;
            }
        });
        if (window.AurvekPhoneHistory) {
            if (!prepend) window.AurvekPhoneHistory.reset();
            window.AurvekPhoneHistory.renderPage(data.phone_history || {}, tempDiv);
        }

        if (!isCurrentConversationView(conversationId, viewGeneration)) {
            return null;
        }

        if (prepend) {
            const anchor = chatMessagesContainer.firstElementChild;
            const anchorTop = anchor ? anchor.getBoundingClientRect().top : 0;
            chatMessagesContainer.insertBefore(tempDiv, chatMessagesContainer.firstChild);
            showPromptInfo();
            if (anchor) {
                const newAnchorTop = anchor.getBoundingClientRect().top;
                chatWindow.scrollTop += newAnchorTop - anchorTop;
            }
        } else {
            chatMessagesContainer.appendChild(tempDiv);
            showPromptInfo();
            chatWindow.scrollTop = chatWindow.scrollHeight;
        }

        const promptAvatar = document.getElementById('chat-title-avatar');
        if (promptAvatar) promptAvatar.disabled = Boolean(window.AurvekEmbed);

        if (messages.length > 0) {
            oldestLoadedMessageId = messages[0].id;
        }
        isCurrentConversationEmpty = messages.length === 0 && oldestLoadedMessageId === null;

        if (targetMessageId && !targetMessageFound && !allMessagesLoaded && attempt < 200) {
            recurse = true;
            releaseActiveMessageLoad(loadState, false);
            return loadMessages(
                conversationId,
                true,
                targetMessageId,
                attempt + 1,
                viewGeneration
            );
        }
        if (targetMessageId && targetMessageFound) {
            setTimeout(() => {
                if (isCurrentConversationView(conversationId, viewGeneration)) {
                    highlightAndScrollToMessage(targetMessageId);
                }
            }, 100);
        }
        return data;
    } catch (error) {
        if (error.name !== 'AbortError' && error.code !== 'session_expired' &&
            isCurrentConversationView(conversationId, viewGeneration)) {
            console.error('Error loading messages:', error);
        }
        return null;
    } finally {
        if (!recurse) {
            releaseActiveMessageLoad(loadState, true);
        }
    }
}

function refreshActiveConversation() {
    if (window.AurvekScratchpad && window.AurvekScratchpad.isActive()) {
        return window.AurvekScratchpad.reloadFeed();
    }
    if (!currentConversationId) {
        return Promise.resolve();
    }

    const conversationId = currentConversationId;
    const viewGeneration = beginConversationViewTransition();

    // Reset pagination so the next fetch pulls fresh messages.
    oldestLoadedMessageId = null;
    allMessagesLoaded = false;
    processedMessageIds.clear();

    return loadMessages(conversationId, false, null, 0, viewGeneration);
}

window.refreshActiveConversation = refreshActiveConversation;
window.refreshBackgroundMessages = refreshBackgroundMessages;

function getChatMessageElementById(messageId) {
    const chatMessagesContainer = document.getElementById('chat-messages-container');
    if (!chatMessagesContainer) return null;
    return chatMessagesContainer.querySelector(`.message[data-message-id="${messageId}"]`);
}

function highlightAndScrollToMessage(messageId) {
    const targetMessage = getChatMessageElementById(messageId);
    if (targetMessage) {
        targetMessage.scrollIntoView({ behavior: 'smooth', block: 'center' });
        // In search mode, use persistent highlight (removed when search clears)
        if (typeof messageSearchState !== 'undefined' && messageSearchState.active) {
            targetMessage.classList.add('highlight-persistent');
            if (typeof window.ensureSearchHighlightDismissButton === 'function') {
                window.ensureSearchHighlightDismissButton(targetMessage);
            }
        } else {
            targetMessage.classList.add('highlight');
            setTimeout(() => {
                targetMessage.classList.remove('highlight');
            }, 2000);
        }
    } else {
        console.error('Message with specified ID not found:', messageId);
    }
}

function enableInputControls() {
    void refreshBackgroundMessages();
    if (window.AurvekEmbed && (window.AurvekEmbed.isExpired() || !canSendMessages)) {
        document.getElementById('loading-indicator').style.display = 'none';
        return;
    }
    // Don't enable if conversation is locked
    if (isCurrentConversationLocked) {
        document.getElementById('loading-indicator').style.display = 'none';
        return;
    }

    document.getElementById('message-text').disabled = false;
    document.querySelector('#form-message button[type="submit"]').disabled = false;
    if (Config.can_send_files) {
        document.getElementById('chat-files').disabled = false;
    }
    const plusBtn = document.getElementById('plus-menu-btn');
    if (plusBtn) plusBtn.disabled = false;
    document.getElementById('loading-indicator').style.display = 'none';
}

function disableInputControls() {
    document.querySelector('#form-message button[type="submit"]').disabled = true;
    document.getElementById('chat-files').disabled = true;
    const plusBtn = document.getElementById('plus-menu-btn');
    if (plusBtn) plusBtn.disabled = true;
    closePlusMenu();
    document.getElementById('loading-indicator').style.display = 'block';
}


function setupInfiniteScroll(conversationId, viewGeneration = conversationViewGeneration) {
    const chatWindow = document.getElementById('chat-window');
    chatWindow.onscroll = function() {
        if (!isCurrentConversationView(conversationId, viewGeneration)) {
            return;
        }
        // Infinite scroll: load older messages when at top
        if (chatWindow.scrollTop <= 1 && !isLoading && !allMessagesLoaded) {
            loadMessages(conversationId, true, null, 0, viewGeneration);
        }

        // Auto-scroll management: detect user scroll intent
        if (isNearBottom(chatWindow)) {
            isUserScrolledUp = false;
        } else {
            isUserScrolledUp = true;
        }

        updateScrollBottomBtn();
    };
}

let isCurrentConversationEmpty = true;
let isFirstCall = true;

function isConversationIncognitoData(conversationData, selectedChat = null) {
    if (conversationData && (
        conversationData.is_incognito === true ||
        conversationData.hidden_from_history === true ||
        conversationData.purge_on_close === true
    )) {
        return true;
    }
    return selectedChat && selectedChat.dataset.isIncognito === 'true';
}

function setIncognitoUiState(isIncognito) {
    currentConversationIncognito = Boolean(isIncognito);
    for (const id of ['incognito-chat-controls', 'incognito-chat-badge',
        'save-incognito-chat-btn', 'close-incognito-chat-btn']) {
        const element = document.getElementById(id);
        if (element) {
            element.hidden = !currentConversationIncognito;
            if (!currentConversationIncognito) {
                window.bootstrap?.Tooltip.getInstance(element)?.hide();
            }
        }
    }
    updateIncognitoChatControls();
    notifyConversationChannelControls();
}

function updateIncognitoChatControls() {
    const saveBtn = document.getElementById('save-incognito-chat-btn');
    const closeBtn = document.getElementById('close-incognito-chat-btn');
    const busy = Boolean(incognitoSavePromise || incognitoClosePromise);
    if (saveBtn) {
        saveBtn.disabled = busy ||
            document.getElementById('send-button')?.onclick === stopReceivingStream;
        saveBtn.setAttribute('aria-busy', incognitoSavePromise ? 'true' : 'false');
        saveBtn.querySelector('span').textContent = incognitoSavePromise ? window.AurvekI18n.t('chat.saving') : window.AurvekI18n.t('chat.save_chat');
    }
    if (closeBtn) closeBtn.disabled = busy;
}

window.updateIncognitoChatControls = updateIncognitoChatControls;

function saveCurrentIncognitoConversation() {
    if (incognitoSavePromise) return incognitoSavePromise;
    if (!currentConversationIncognito || !currentConversationId || incognitoClosePromise) {
        return Promise.resolve(false);
    }
    if (document.getElementById('send-button')?.onclick === stopReceivingStream) {
        NotificationModal.toast(window.AurvekI18n.t('chat.save_wait'), 'info');
        return Promise.resolve(false);
    }
    const savingId = currentConversationId;
    window.bootstrap?.Tooltip.getInstance(document.getElementById('save-incognito-chat-btn'))?.hide();
    incognitoSavePromise = secureFetch(`/api/conversations/${savingId}/incognito/save`, {
        method: 'POST'
    })
    .then(async response => {
        const data = response ? await response.json() : null;
        if (!response?.ok || !data?.success || !data.conversation) {
            throw Object.assign(new Error('Chat save failed'), { uiMessage: data?.error || data?.detail });
        }
        // Keep the current messages, draft and scroll position intact.
        if (conversationIdsMatch(currentConversationId, savingId)) {
            setIncognitoUiState(false);
            localStorage.setItem('activeConversationId', savingId);
            window.ChatWarmup?.resetForConversation(savingId);
        }
        addConversationElement(data.conversation, data.conversation.chat_name, currentConversationId);
        sortDynamicChats();
        if (conversationIdsMatch(currentConversationId, savingId)) {
            window.selectedChat = document.querySelector(`#sidebar [data-conversation-id="${savingId}"]`);
            notifyConversationChannelControls();
        }
        NotificationModal.toast(window.AurvekI18n.t('chat.chat_saved'), 'success');
        return true;
    })
    .catch(error => {
        console.error('Error saving incognito conversation:', error);
        NotificationModal.toast(error.uiMessage || window.AurvekI18n.t('chat.save_error'), 'error');
        return false;
    })
    .finally(() => {
        incognitoSavePromise = null;
        updateIncognitoChatControls();
    });
    updateIncognitoChatControls();
    return incognitoSavePromise;
}

function applyUpdatedConversationCards(conversations) {
    if (!Array.isArray(conversations) || !conversations.length) return;
    const externalChatsContainer = document.querySelector('#external-chats-container');
    const dynamicChatsContainer = document.querySelector('#dynamic-chats-container');
    conversations.forEach(conversation => {
        const existing = document.querySelector(
            `[data-conversation-id="${conversation.id}"]`
        );
        if (existing) {
            updateSingleConversation(
                existing,
                conversation,
                externalChatsContainer,
                dynamicChatsContainer
            );
        } else if (conversationHasExternalChannel(conversation)) {
            const element = document.createElement('a');
            updateSingleConversation(
                element,
                conversation,
                externalChatsContainer,
                dynamicChatsContainer
            );
        }
    });
    sortDynamicChats();
    updateExternalSection();
}

window.applyUpdatedConversationCards = applyUpdatedConversationCards;
window.addEventListener('aurvek:conversation-cards-updated', event => {
    applyUpdatedConversationCards(event.detail?.updatedConversations || []);
});

function visibleConversationCardData(conversationId) {
    const element = document.querySelector(
        `[data-conversation-id="${conversationId}"]`
    );
    if (!element) return null;
    const conversation = {
        ...(element._conversationData || {}),
        id: Number(conversationId)
    };
    if (!Array.isArray(conversation.external_channels)) {
        conversation.external_channels = String(
            element.dataset.externalChannels || ''
        ).split(/\s+/).filter(Boolean);
    }
    if (conversation.folder_id === undefined && element.dataset.folderId) {
        conversation.folder_id = Number(element.dataset.folderId);
    }
    return conversation;
}

function phoneBindingCardSummary(binding) {
    if (!binding || typeof binding !== 'object') return null;
    return {
        id: Number(binding.id),
        contact_id: Number(binding.contact_id),
        display_name: String(binding.display_name || window.AurvekI18n.t('chat.phone_contact')),
        allow_inbound: Boolean(binding.allow_inbound),
        allow_outbound: Boolean(binding.allow_outbound)
    };
}

function phoneChannelCard(conversationId, binding) {
    const conversation = visibleConversationCardData(conversationId);
    if (!conversation) return null;
    const channels = new Set(getConversationExternalChannels(conversation));
    if (binding) {
        channels.add('phone');
    } else {
        channels.delete('phone');
    }
    conversation.external_channels = EXTERNAL_CHANNEL_ORDER.filter(
        channel => channels.has(channel)
    );
    conversation.phone_binding = phoneBindingCardSummary(binding);
    return conversation;
}

window.addEventListener('aurvek:phone-binding-changed', event => {
    const detail = event.detail || {};
    const previousId = Number(detail.previousConversationId);
    const conversationId = Number(detail.conversationId);
    const updatedConversations = [];
    if (Number.isInteger(previousId) && previousId > 0 && previousId !== conversationId) {
        const previousCard = phoneChannelCard(previousId, null);
        if (previousCard) updatedConversations.push(previousCard);
    }
    if (Number.isInteger(conversationId) && conversationId > 0) {
        const currentCard = phoneChannelCard(conversationId, detail.binding);
        if (currentCard) updatedConversations.push(currentCard);
    }
    if (updatedConversations.length) {
        window.dispatchEvent(new CustomEvent('aurvek:conversation-cards-updated', {
            detail: { updatedConversations }
        }));
    }
});

function closeCurrentIncognitoConversation() {
    if (incognitoSavePromise) return incognitoSavePromise;
    if (incognitoClosePromise) return incognitoClosePromise;
    if (!currentConversationIncognito || !currentConversationId) {
        return Promise.resolve(false);
    }
    const closingId = currentConversationId;
    window.bootstrap?.Tooltip.getInstance(document.getElementById('close-incognito-chat-btn'))?.hide();
    incognitoClosePromise = secureFetch(`/api/conversations/${closingId}/incognito/close`, {
        method: 'POST'
    })
    .then(async response => {
        const data = response ? await response.json() : null;
        if (!response?.ok || !data?.success) {
            throw new Error(data?.error || window.AurvekI18n.t('chat.incognito_close_error'));
        }
        if (data.already_saved) {
            if (conversationIdsMatch(currentConversationId, closingId)) {
                setIncognitoUiState(false);
                localStorage.setItem('activeConversationId', closingId);
            }
            return true;
        }
        removeConversationElement(closingId);
        loadedConversationIds.delete(Number(closingId));
        loadedConversationIds.delete(String(closingId));
        if (String(currentConversationId) === String(closingId)) {
            window.AurvekAnnotations?.clearPending?.();
            currentConversationId = null;
            notifyConversationChannelControls();
            localStorage.removeItem('activeConversationId');
            setIncognitoUiState(false);
            const chatMessagesContainer = document.getElementById('chat-messages-container');
            if (chatMessagesContainer) {
                chatMessagesContainer.innerHTML = '';
            }
        }
        return true;
    })
    .catch(error => {
        console.error('Error closing incognito conversation:', error);
        NotificationModal.error(() => window.AurvekI18n.t('chat.close_failed'), () => window.AurvekI18n.t('chat.incognito_close_error'));
        return false;
    })
    .finally(() => {
        incognitoClosePromise = null;
        updateIncognitoChatControls();
    });
    updateIncognitoChatControls();
    return incognitoClosePromise;
}

function maybeCloseCurrentIncognitoBeforeLeaving() {
    if (incognitoSavePromise) return incognitoSavePromise;
    if (!currentConversationIncognito || !currentConversationId) {
        return Promise.resolve(true);
    }
    return closeCurrentIncognitoConversation().then(result => result !== false);
}

window.confirmLeaveCurrentIncognito = maybeCloseCurrentIncognitoBeforeLeaving;

function initIncognitoChatControls() {
    for (const id of ['save-incognito-chat-btn', 'close-incognito-chat-btn']) {
        const button = document.getElementById(id);
        if (button && window.bootstrap?.Tooltip) {
            bootstrap.Tooltip.getOrCreateInstance(button, {
                container: 'body', placement: 'bottom', trigger: 'hover focus'
            });
        }
    }
    const saveBtn = document.getElementById('save-incognito-chat-btn');
    if (saveBtn) {
        saveBtn.addEventListener('click', function(e) {
            e.preventDefault();
            void saveCurrentIncognitoConversation();
        });
    }
    const newIncognitoBtn = document.getElementById('new-incognito-chat-btn');
    if (newIncognitoBtn) {
        newIncognitoBtn.addEventListener('click', function(e) {
            e.preventDefault();
            const dropdownToggle = document.querySelector('.btn-group .dropdown-toggle-split[data-bs-toggle="dropdown"]');
            if (dropdownToggle && typeof bootstrap !== 'undefined') {
                bootstrap.Dropdown.getOrCreateInstance(dropdownToggle).hide();
            }
            SessionManager.validateSession(true).then(isValid => {
                if (isValid) {
                    startNewConversation(null, { incognito: true });
                }
            });
        });
    }

    const closeBtn = document.getElementById('close-incognito-chat-btn');
    if (closeBtn) {
        closeBtn.addEventListener('click', function(e) {
            e.preventDefault();
            closeCurrentIncognitoConversation().then(closed => {
                if (closed) {
                    startNewConversation();
                }
            });
        });
    }

    window.addEventListener('pagehide', function() {
        if (!currentConversationIncognito || !currentConversationId) return;
        // An in-flight save decides persistence; do not race it with deletion.
        if (incognitoSavePromise || incognitoClosePromise) return;
        const url = `/api/conversations/${currentConversationId}/incognito/close`;
        if (navigator.sendBeacon) {
            navigator.sendBeacon(url, new Blob([], { type: 'application/json' }));
        } else {
            fetch(url, { method: 'POST', keepalive: true }).catch(() => {});
        }
        localStorage.removeItem('activeConversationId');
    });
}

function getSelectedNewChatLlmId(options = {}) {
    options = options || {};
    const explicitLlmId = options.llm_id !== undefined ? options.llm_id : options.llmId;
    const rawValue = explicitLlmId !== undefined && explicitLlmId !== null && explicitLlmId !== ''
        ? explicitLlmId
        : document.getElementById('llmDropdown')?.value;
    const parsed = parseInt(rawValue, 10);
    return isNaN(parsed) || parsed <= 0 ? null : parsed;
}

window.getSelectedNewChatLlmId = getSelectedNewChatLlmId;

function activeConversationHasExternalAccess() {
    const selected = window.selectedChat &&
        conversationIdsMatch(
            window.selectedChat.dataset?.conversationId,
            currentConversationId
        )
        ? window.selectedChat
        : document.querySelector(
            `.active-chat[data-conversation-id="${currentConversationId}"]`
        );
    if (!selected) return false;
    const data = selected._conversationData || {};
    const bindingCount = parseInt(data.external_bindings?.effective_count || 0, 10);
    return Boolean(
        conversationHasExternalChannel(data) ||
        getConversationExternalChannels({
            external_channels: selected.dataset?.externalChannels?.split(/\s+/).filter(Boolean),
            external_platform: selected.dataset?.externalPlatform
        }).length ||
        selected.dataset?.externalPlatform ||
        data.external_platform ||
        (Number.isInteger(bindingCount) && bindingCount > 0) ||
        selected.classList?.contains('external-device-row')
    );
}

window.activeConversationHasExternalAccess = activeConversationHasExternalAccess;

function getActiveConversationPromptId() {
    const selected = window.selectedChat &&
        conversationIdsMatch(
            window.selectedChat.dataset?.conversationId,
            currentConversationId
        )
        ? window.selectedChat
        : document.querySelector(
            `.active-chat[data-conversation-id="${currentConversationId}"]`
        );
    const rawPromptId = selected?.dataset?.promptId ||
        selected?._conversationData?.prompt_id;
    const parsedPromptId = parseInt(rawPromptId, 10);
    return Number.isInteger(parsedPromptId) && parsedPromptId > 0
        ? parsedPromptId
        : null;
}

window.getActiveConversationPromptId = getActiveConversationPromptId;

function startNewConversation(promptId = null, options = {}) {
    if (admin_view) {
        return Promise.resolve();
    }
    const incognito = options && options.incognito === true;
    const forceCreate = options && options.__forceCreate === true;
    const activeFolderId = typeof window.getActiveConversationFolderId === 'function'
        ? window.getActiveConversationFolderId()
        : null;
    const reuseLocationMatches = activeFolderId === null;
    const selectedPromptId = parseInt(
        document.getElementById('promptDropdown')?.value,
        10
    );
    const reuseContextMatches = promptId === null &&
        Number.isInteger(selectedPromptId) &&
        selectedPromptId === getActiveConversationPromptId() &&
        !(window.AurvekScratchpad && window.AurvekScratchpad.isActive()) &&
        !currentConversationIncognito &&
        !activeConversationHasExternalAccess();

    if (!forceCreate && reuseLocationMatches && reuseContextMatches &&
        !incognito && !isFirstCall && isCurrentConversationEmpty) {
        if (window.modelSelector?.reconcileDefaultForEmptyConversation &&
            currentConversationId) {
            const reuseConversationId = currentConversationId;
            const reuseViewGeneration = conversationViewGeneration;
            return window.modelSelector.reconcileDefaultForEmptyConversation(
                reuseConversationId,
                reuseViewGeneration
            ).then(reused => {
                if (reused) return true;
                if (!isCurrentConversationView(
                    reuseConversationId,
                    reuseViewGeneration
                )) return false;
                return startNewConversation(promptId, {
                    ...options,
                    __forceCreate: true
                });
            });
        }
        return startNewConversation(promptId, {
            ...options,
            __forceCreate: true
        });
    }

    hideScrollNavButtons();

    // If promptId is not passed, get it from the dropdown
    if (promptId === null) {
        const promptDropdown = document.getElementById('promptDropdown');
        if (promptDropdown) {
            promptId = promptDropdown.value;
        }
    }
    
    let body = {};
    if (promptId !== null) {
        body.prompt_id = promptId;
    }
    if (incognito) {
        body.incognito = true;
    }
    const llmId = getSelectedNewChatLlmId(options);
    if (llmId !== null) {
        body.llm_id = llmId;
    }
    const requestViewGeneration = conversationViewGeneration;

    return maybeCloseCurrentIncognitoBeforeLeaving().then(canContinue => {
        if (!canContinue) {
            return Promise.resolve();
        }
        return secureFetch('/api/conversations/new', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
            },
            body: JSON.stringify(body)
        });
    })
    .then(response => {
        if (!response) {
            // secureFetch returned null (likely session expired)
            throw Object.assign(new Error('Session expired'), { code: 'session_expired' });
        }
        return response.json();
    })
    .then(data => {
        if (requestViewGeneration !== conversationViewGeneration) {
            return null;
        }
        startDate = new Date(); 
        if (!data.hidden_from_history && !data.is_incognito) {
            addConversationElement(data, data.name, null, true);
        }
        return continueConversation(data.id, data.name, data.machine, false, null, data);
    })
    .then(result => {
        if (result === null ||
            conversationViewGeneration !== requestViewGeneration + 1) {
            return;
        }
        isCurrentConversationEmpty = true; 
        isFirstCall = false;
    })
    .catch(error => {
        if (error.code === 'session_expired') {
            // Session validation was already handled by secureFetch, no need to log as error
            return;
        }
        console.error('Error starting a new conversation:', error);
    });
}

function stopReceivingStream(event) {
    if (event) {
        event.preventDefault();
    }
    if (window.AurvekEmbed) {
        // Keep the shared stream alive until the server settles it; the parent
        // receives a close acknowledgement only after real activity is idle.
        void window.AurvekEmbed.stopActivity();
        return;
    }
    userStopped = true;
    if (controller) {
        try {
            controller.abort();
        } catch (err) {
            console.warn('Could not abort active request:', err);
        }
    }

    fetch(`/api/conversations/${currentConversationId}/stop`, {
        method: 'POST'
    }).then(response => {
        if (response.ok) {
        } else {
            console.error('Server failed to acknowledge stop request.');
        }
    }).catch(error => {
        console.error('Error sending stop request:', error);
    });

    toggleSendButton();
    removeLoadingIndicator();
}

function toggleBookmark(messageId, conversationId, bookmarkIcon) {
    const isCurrentlyBookmarked = bookmarkIcon.classList.contains('bookmarked');
    const action = isCurrentlyBookmarked ? 'remove' : 'add';

    // Get the correct conversationId from the data-conversationId attribute of the icon
    const correctConversationId = bookmarkIcon.dataset.bookmarkConversationId || conversationId;

    fetch(`/api/conversations/${correctConversationId}/bookmark`, {
        method: 'POST',
        headers: {
            'Content-Type': 'application/json',
        },
        body: JSON.stringify({ 
            message_id: messageId,
            action: action 
        })
    })
    .then(response => response.json())
    .then(data => {
        if (data.success) {
            if (action === 'add') {
                bookmarkIcon.classList.add('fa-check');
                setTimeout(() => {
                    bookmarkIcon.classList.remove('fa-check');
                    bookmarkIcon.classList.add('bookmarked');
                    bookmarkIcon.style.display = 'inline';
                }, 1000);
            } else {
                bookmarkIcon.classList.add('fade-out');
                setTimeout(() => {
                    bookmarkIcon.classList.remove('bookmarked');
                    bookmarkIcon.classList.remove('fade-out');
                    bookmarkIcon.style.display = 'none';
                    
                    if (isMyBookmarksView()) {
                        bookmarkIcon.closest('.message').remove();
                    }
                }, 300);
            }
        } else {
            console.error(`Error ${action === 'add' ? 'adding' : 'removing'} message ${action === 'add' ? 'to' : 'from'} favorites:`, data.error);
        }
    })
    .catch(error => {
        console.error(`Error ${action === 'add' ? 'adding' : 'removing'} message ${action === 'add' ? 'to' : 'from'} favorites:`, error);
    });
}

function loadBookmarkedMessages() {
    const myBookmarksBtn = document.getElementById('my-bookmarks-btn');
    if (myBookmarksBtn.classList.contains('active-bookmarks')) {
        return Promise.resolve();
    }
    if (activeBookmarksLoad) {
        return activeBookmarksLoad.promise;
    }

    const viewGeneration = beginConversationViewTransition();
    window.AurvekAnnotations?.clearPending?.();
    if (window.AurvekScratchpad && window.AurvekScratchpad.isActive()) {
        window.AurvekScratchpad.exitMode();
    }
    currentConversationId = null;
    notifyConversationChannelControls();
    const bookmarksController = new AbortController();
    const loadState = {
        generation: viewGeneration,
        controller: bookmarksController,
        promise: null
    };
    activeBookmarksLoad = loadState;

    const isActiveBookmarksRequest = () => (
        activeBookmarksLoad === loadState &&
        conversationViewGeneration === viewGeneration &&
        !bookmarksController.signal.aborted
    );

    loadState.promise = secureFetch('/api/bookmarks', {
        signal: bookmarksController.signal
    })
    .then(response => {
        if (!response || !isActiveBookmarksRequest()) return null;
        if (!response.ok) throw new Error('Could not load bookmarks');
        return response.json();
    })
    .then(messages => {
        if (!Array.isArray(messages) || !isActiveBookmarksRequest()) return;

        const chatMessagesContainer = document.getElementById('chat-messages-container');
        chatMessagesContainer.innerHTML = '';
        const localProcessedMessageIds = new Set();
        
        const chatTitle = document.querySelector('.chatbot-info h4');
        const chatModel = document.getElementById('chat-model');
        currentChatView = 'bookmarks';
        chatTitle.textContent = window.AurvekI18n.t('chat.bookmarks');
        chatTitle.title = '';
        chatModel.textContent = '';

        // Replace avatar with bookmark icon
        const chatTitleAvatar = document.getElementById('chat-title-avatar');
        chatTitleAvatar.innerHTML = '<i class="fas fa-bookmark" style="font-size:1.4rem;opacity:0.7"></i>';

        // Hide model selector and extension selector (not applicable)
        const modelSelectorContainer = document.querySelector('.model-selector-container');
        if (modelSelectorContainer) modelSelectorContainer.style.display = 'none';
        const extensionSelector = document.getElementById('extension-selector-container');
        if (extensionSelector) extensionSelector.style.display = 'none';
        
        // Group messages by conversation (local variable)
        let localConversationId = null;
        messages.forEach(message => {
            if (message.conversation_id !== localConversationId) {
                localConversationId = message.conversation_id;
                const header = document.createElement('div');
                header.className = 'bookmark-conversation-header';
                header.title = window.AurvekI18n.t('chat.click_conversation');
                const name = document.createElement('span');
                name.className = 'bookmark-conversation-name';
                name.textContent = message.chat_name || window.AurvekI18n.t('chat.chat_id', { id: message.conversation_id });
                header.appendChild(name);
                header.addEventListener('click', () => {
                    if (message.is_scratchpad && window.AurvekScratchpad && typeof window.AurvekScratchpad.open === 'function') {
                        window.AurvekScratchpad.open();
                    } else {
                        continueConversation(message.conversation_id, message.chat_name);
                    }
                });
                chatMessagesContainer.appendChild(header);
            }
            processMessage(
                message,
                chatMessagesContainer,
                false,
                localProcessedMessageIds
            );
        });

        // Remove all rollback icons
        document.querySelectorAll('.rollback-icon').forEach(icon => icon.remove());

        document.getElementById('message-input-container').style.display = 'none';
        const lockedBanner = document.getElementById('locked-conversation-banner');
        if (lockedBanner) lockedBanner.style.display = 'none';

        // Change the active chat to previously-active-chat
        const activeChat = document.querySelector('.list-group-item-action.active-chat');
        if (activeChat) {
            activeChat.classList.remove('active-chat');
            activeChat.classList.add('previously-active-chat');
        }
        
        // Deactivate other chats, but keep the previously-active-chat
        document.querySelectorAll('.list-group-item-action').forEach(function(item) {
            if (!item.classList.contains('previously-active-chat')) {
                item.classList.remove('active-chat', 'active-bookmarks');
            }
        });
        
        // Activate My Bookmarks button
        myBookmarksBtn.classList.add('active-bookmarks');
    })
    .catch(error => {
        if (error.name !== 'AbortError' && isActiveBookmarksRequest()) {
            console.error('Error loading bookmarked messages:', error);
        }
    })
    .finally(() => {
        if (activeBookmarksLoad === loadState) {
            activeBookmarksLoad = null;
        }
    });

    return loadState.promise;
}

const myBookmarksButton = document.getElementById('my-bookmarks-btn');
if (myBookmarksButton) {
    myBookmarksButton.addEventListener('click', function(e) {
        e.preventDefault();
        loadBookmarkedMessages();
    });
}

/* Scroll navigation buttons */

function navScrollToTop() {
    const chatWindow = document.getElementById('chat-window');
    chatWindow.scrollTo({ top: 0, behavior: 'smooth' });
}

function navScrollToBottom() {
    const chatWindow = document.getElementById('chat-window');
    chatWindow.scrollTo({ top: chatWindow.scrollHeight, behavior: 'smooth' });
}

function updateScrollBottomBtn() {
    const btn = document.getElementById('scroll-bottom-btn');
    if (!btn) return;
    btn.classList.toggle('visible', isUserScrolledUp);
}

function hideScrollNavButtons() {
    document.getElementById('scroll-top-btn')?.classList.remove('visible');
    document.getElementById('scroll-bottom-btn')?.classList.remove('visible');
}

// Scroll-to-top: show on mouse hover in upper zone of chat area
(function initScrollTopHover() {
    const windowChat = document.getElementById('window-chat');
    const btn = document.getElementById('scroll-top-btn');
    if (!windowChat || !btn) return;

    const HOVER_ZONE_HEIGHT = 120;

    windowChat.addEventListener('mousemove', function(e) {
        const rect = windowChat.getBoundingClientRect();
        const relativeY = e.clientY - rect.top;
        btn.classList.toggle('visible', relativeY <= HOVER_ZONE_HEIGHT);
    });

    windowChat.addEventListener('mouseleave', function() {
        btn.classList.remove('visible');
    });
})();

document.getElementById('scroll-top-btn')?.addEventListener('click', navScrollToTop);
document.getElementById('scroll-bottom-btn')?.addEventListener('click', navScrollToBottom);

// Dynamic layout positioning via CSS custom properties on :root
// Used by scroll-nav buttons and sidebar-user alignment
(function initScrollNavPositioning() {
    const header = document.querySelector('.chatbot-info');
    const inputBar = document.getElementById('message-input-container');
    if (!header || !inputBar) return;

    const root = document.documentElement;
    const observer = new ResizeObserver(entries => {
        for (const entry of entries) {
            if (entry.target === header) {
                root.style.setProperty('--chat-header-h', entry.target.offsetHeight + 'px');
            } else if (entry.target === inputBar) {
                root.style.setProperty('--chat-input-h', entry.target.offsetHeight + 'px');
            }
        }
    });

    observer.observe(header);
    observer.observe(inputBar);
})();

async function handleResponse(response) {
    removeLoadingIndicator();
    switch (response.status) {
        case 402:
            showInsufficientBalancePopup();
            break;
        case 204:
            break;
        case 500:
            const data = await response.json();
            NotificationModal.error(() => window.AurvekI18n.t('chat.server_error'), data.error);
            break;
        default:
            if (response.ok) {
                const data = await response.json();
                if (data["prompt"]) {
                    document.getElementById('message-text').value = data["prompt"];
                    document.getElementById('send-button').click();
                }
            } else {
            }
            break;
    }
}

function showPromptInfo() {
    const chatMessagesContainer = document.getElementById('chat-messages-container');
    const existingPromptInfo = chatMessagesContainer.querySelector('.prompt-info');

    if (existingPromptInfo) {
        existingPromptInfo.remove();
    }

    if (allMessagesLoaded) {
        chatMessagesContainer.insertBefore(createPromptInfoCard(), chatMessagesContainer.firstChild);
    }
}

function createPromptInfoCard() {
    const promptInfo = document.createElement('div');
    promptInfo.classList.add('prompt-info');

    const infoContainer = document.createElement('div');
    infoContainer.classList.add('prompt-info-container');

    const imageSection = document.createElement('div');
    imageSection.classList.add('prompt-image-section');
    imageSection.style.position = 'relative';

    const initialContainer = document.createElement('div');
    initialContainer.classList.add('prompt-initial');
    const initial = (botname || window.AurvekI18n.t('chat.assistant')).charAt(0).toUpperCase();
    initialContainer.textContent = initial;
    initialContainer.title = botname || window.AurvekI18n.t('chat.assistant');
    imageSection.appendChild(initialContainer);

    const displayAvatarUrl = (
        typeof botProfilePicture128 !== 'undefined' && botProfilePicture128
    ) || (
        typeof botProfilePicture !== 'undefined' && botProfilePicture
    ) || '';
    const fullsizeAvatarUrl = (
        typeof botProfilePictureFullsize !== 'undefined' && botProfilePictureFullsize
    ) || displayAvatarUrl;

    if (displayAvatarUrl) {
        const img = document.createElement('img');
        img.src = displayAvatarUrl;
        img.alt = botname || window.AurvekI18n.t('chat.assistant');
        img.style.position = 'absolute';
        img.style.top = '0';
        img.style.left = '0';
        img.style.width = '100%';
        img.style.height = '100%';
        img.style.objectFit = 'cover';

        img.style.cursor = 'pointer';
        img.title = window.AurvekI18n.t('chat.photo_full');
        img.dataset.fullsize = fullsizeAvatarUrl;
        img.onclick = function() {
            imageHandler.showFullsize(this.dataset.fullsize, null);
        };

        imageSection.appendChild(img);
    }
    
    const textSection = document.createElement('div');
    textSection.classList.add('prompt-text-section');
    
    const promptName = document.createElement('h3');
    promptName.classList.add('prompt-name');
    promptName.textContent = botname || window.AurvekI18n.t('chat.assistant');
    
    textSection.appendChild(promptName);

	const description = document.createElement('p');
	description.classList.add('prompt-description');
	description.textContent = promptDescription;
	textSection.appendChild(description);

    // Add extension level pills if available
    if (window.extensionSelector && window.extensionSelector.extensions.length > 0) {
        const pillsDiv = document.createElement('div');
        pillsDiv.className = 'extension-pills-row mt-2';
        window.extensionSelector.extensions.forEach(ext => {
            const isActive = ext.id === window.extensionSelector.currentExtensionId;
            const pill = document.createElement('span');
            pill.className = 'extension-pill';
            if (isActive) pill.classList.add('active');
            pill.textContent = String(ext.name || '');
            pillsDiv.appendChild(pill);
        });
        textSection.appendChild(pillsDiv);
    }

    infoContainer.appendChild(imageSection);
    infoContainer.appendChild(textSection);
    promptInfo.appendChild(infoContainer);

    return promptInfo;
}

function initializePromptInfoModal() {
    const modal = document.getElementById('promptInfoModal');
    if (!modal) return;
    modal.addEventListener('show.bs.modal', event => {
        const avatar = document.getElementById('chat-title-avatar');
        if (!currentConversationId || !avatar || avatar.disabled) {
            event.preventDefault();
            return;
        }
        const card = createPromptInfoCard();
        const photo = card.querySelector('img');
        if (photo) {
            photo.onclick = () => {
                photo.onclick = null;
                // Close the modal backdrop before opening the existing image viewer.
                modal.addEventListener('hidden.bs.modal', () => {
                    imageHandler.showFullsize(photo.dataset.fullsize, null);
                }, { once: true });
                bootstrap.Modal.getInstance(modal).hide();
            };
        }
        document.getElementById('prompt-info-modal-body').replaceChildren(card);
    });
}

// Model Selector functionality
class ModelSelector {
    constructor() {
        this.dropdownMenu = document.getElementById('model-dropdown-menu');
        this.dropdownIcon = document.getElementById('model-dropdown-icon');
        this.modelSelectorContainer = document.querySelector('.model-selector-container');
        this.dropdownContent = document.getElementById('model-dropdown-content');
        this.chatModel = document.getElementById('chat-model');
        this.currentModel = null;
        this.currentLlmId = null;
        this.forcedLlmId = null;
        this.hideLlmName = false;
        this.allowedLlms = null;
        this.requestGeneration = 0;
        this.identityRevision = 0;
        this.conversationIdentityRevisions = new Map();


        if (this.dropdownMenu) {
            // Initialize dropdown menu
        }
        
        this.init();
    }
    
    init() {
        // Initialize event listeners
        if (this.modelSelectorContainer) {
            this.modelSelectorContainer.addEventListener('click', (e) => {
                e.stopPropagation();
                this.toggleDropdown();
            });
        }
        
        // Close dropdown when clicking outside
        document.addEventListener('click', (e) => {
            if (!this.dropdownMenu.contains(e.target) && !this.modelSelectorContainer.contains(e.target)) {
                this.closeDropdown();
            }
        });
        
        // Populate models on page load
        this.populateModels();
    }
    
    populateModels(filterIds = null) {

        if (!window.availableModels || !this.dropdownContent) {
            return;
        }

        const models = window.availableModels.filter(model =>
            model.enabled !== false && model.enabled !== 0 &&
            (!filterIds || filterIds.includes(model.id)));

        // Group models by machine
        const groupedModels = {};
        models.forEach(model => {
            if (!groupedModels[model.machine]) {
                groupedModels[model.machine] = [];
            }
            groupedModels[model.machine].push(model);
        });
        
        
        let html = '';
        
        // Sort machines: put GPT first, then alphabetically
        const sortedMachines = Object.keys(groupedModels).sort((a, b) => {
            if (a === 'GPT') return -1;
            if (b === 'GPT') return 1;
            return a.localeCompare(b, window.AurvekI18n.locale);
        });
        
        sortedMachines.forEach((machine, groupIndex) => {
            if (groupIndex > 0) {
                html += '<div style="height: 4px;"></div>'; // Separator
            }
            
            const safeMachine = escapeHtml(machine);
            html += `<div class="model-group">`;
            html += `<div class="model-group-header">${safeMachine}</div>`;
            
            // Sort models within each group
            const sortedModels = groupedModels[machine].sort((a, b) => (a.display_name || a.model).localeCompare(b.display_name || b.model, window.AurvekI18n.locale));
            
            sortedModels.forEach(model => {
                const displayText = escapeHtml(String(model.display_name || model.model || ''));
                const safeModel = escapeHtml(String(model.model || ''));
                html += `
                    <div class="model-item" data-llm-id="${model.id}" data-model="${safeModel}">
                        <span>${displayText}</span>
                    </div>
                `;
            });
            
            html += '</div>';
        });
        
        this.dropdownContent.innerHTML = html;
        
        
        // Add click listeners to model items
        this.dropdownContent.querySelectorAll('.model-item').forEach(item => {
            item.addEventListener('click', (e) => {
                e.stopPropagation();
                const llmId = parseInt(item.dataset.llmId, 10);
                const modelName = item.dataset.model;
                this.selectModel(llmId, modelName);
            });
        });
    }
    
    updateCurrentModel(modelName, llmId = null) {
        this.identityRevision = (Number.isInteger(this.identityRevision)
            ? this.identityRevision
            : 0) + 1;
        this.currentModel = modelName;

        const parsedLlmId = parseInt(llmId, 10);
        if (Number.isInteger(parsedLlmId) && parsedLlmId > 0) {
            // Preserve the backend identity even if the row is no longer in the
            // user's current selector (for example after unlink). That lets a
            // legacy conversation switch away from a now-hidden GPTSub row.
            this.currentLlmId = parsedLlmId;
            window.conversationModelIdentityUnknown = false;
        } else {
            // Provider identity cannot be reconstructed from a model string.
            // Keep this view fail-closed until /details supplies the exact id.
            this.currentLlmId = null;
            window.conversationModelIdentityUnknown = true;
        }
        
        refreshModelAvailabilityBanner();
        // Update UI to show current model
        this.updateModelDisplay();
        if (typeof ApiKeyManager !== 'undefined') {
            ApiKeyManager.updateUI();
        }
        if (typeof window.updateConversationBalanceAvailability === 'function') {
            window.updateConversationBalanceAvailability();
        }
        
        // Refresh reasoning capability for the exact selected LLM id.
        if (window.updateReasoningControl) {
            setTimeout(() => {
                window.updateReasoningControl();
            }, 100);
        }
    }
    
    updateModelDisplay() {
        // Update current model highlighting in dropdown
        this.dropdownContent.querySelectorAll('.model-item').forEach(item => {
            item.classList.remove('current');
            if (this.currentLlmId !== null &&
                Number(item.dataset.llmId) === Number(this.currentLlmId)) {
                item.classList.add('current');
            }
        });
    }

    cancelPendingRequest() {
        this.requestGeneration += 1;
        if (typeof window.invalidateConversationModelMutations === 'function') {
            window.invalidateConversationModelMutations();
        }
    }

    isRequestCurrent(state) {
        return this.requestGeneration === state.requestGeneration &&
            isCurrentConversationView(state.conversationId, state.viewGeneration);
    }

    scheduleMutation(task) {
        if (typeof window.enqueueConversationModelMutation === 'function') {
            return window.enqueueConversationModelMutation(task);
        }
        return Promise.resolve().then(task).then(
            value => ({ value, error: null, isLatest: true }),
            error => ({ value: null, error, isLatest: true })
        );
    }

    async requestModelUpdate(state, onlyIfEmpty = false) {
        const response = await fetch(`/api/conversations/${state.conversationId}/model`, {
            method: 'PATCH',
            headers: {
                'Content-Type': 'application/json',
            },
            credentials: 'include',
            body: JSON.stringify({
                llm_id: state.llmId,
                only_if_empty: onlyIfEmpty
            })
        });
        const result = await response.json().catch(() => ({}));
        if (!response.ok) {
            throw Object.assign(new Error('Model update failed'), { uiMessage: result.detail });
        }
        if (!result.success) {
            throw new Error(window.AurvekI18n.t('chat.model_update_error'));
        }
        return result;
    }

    applyCommittedModel(
        llmId,
        modelName,
        conversationId = currentConversationId,
        viewGeneration = conversationViewGeneration,
        providerHealth = null
    ) {
        const parsedLlmId = parseInt(llmId, 10);
        if (!Number.isInteger(parsedLlmId) || parsedLlmId <= 0) {
            return false;
        }

        this.cacheCommittedModel(conversationId, parsedLlmId, modelName);
        if (!isCurrentConversationView(conversationId, viewGeneration)) {
            return false;
        }

        this.currentModel = modelName;
        this.currentLlmId = parsedLlmId;
        this.identityRevision = (Number.isInteger(this.identityRevision)
            ? this.identityRevision
            : 0) + 1;
        window.conversationModelIdentityUnknown = false;
        setCurrentModelAvailability(true, parsedLlmId);
        setCurrentProviderHealth(providerHealth, parsedLlmId);

        const modelData = (window.availableModels || []).find(
            model => Number(model.id) === parsedLlmId
        );
        this.chatModel.textContent = this.hideLlmName
            ? window.AurvekI18n.t('chat.ai')
            : (modelData?.display_name || modelName);
        this.updateModelDisplay();
        if (typeof ApiKeyManager !== 'undefined') {
            ApiKeyManager.updateUI();
        }
        if (typeof window.updateConversationBalanceAvailability === 'function') {
            window.updateConversationBalanceAvailability();
        }
        if (window.updateReasoningControl) {
            window.updateReasoningControl();
        }
        return true;
    }

    cacheCommittedModel(conversationId, llmId, modelName) {
        this.bumpConversationIdentityRevision(conversationId);
        document.querySelectorAll(
            `[data-conversation-id="${conversationId}"]`
        ).forEach(element => {
            element.dataset.llmId = String(llmId);
            element.dataset.llmModel = modelName;
            if (element._conversationData) {
                element._conversationData.llm_id = Number(llmId);
                element._conversationData.llm_model = modelName;
            }
        });
    }

    invalidateCachedModel(conversationId) {
        this.bumpConversationIdentityRevision(conversationId);
        document.querySelectorAll(
            `[data-conversation-id="${conversationId}"]`
        ).forEach(element => {
            delete element.dataset.llmId;
            delete element.dataset.llmModel;
            if (element._conversationData) {
                delete element._conversationData.llm_id;
                delete element._conversationData.llm_model;
            }
        });
    }

    async reconcileConversationModelIdentity(conversationId) {
        const identityRevision = this.getConversationIdentityRevision(
            conversationId
        );
        try {
            const response = await fetch(
                `/api/conversations/${conversationId}/details`,
                { credentials: 'include' }
            );
            if (!response.ok) throw new Error('model identity refresh failed');
            const details = await response.json();
            const parsedLlmId = parseInt(details.llm_id, 10);
            if (!Number.isInteger(parsedLlmId) || parsedLlmId <= 0 ||
                typeof details.model !== 'string' || !details.model) {
                throw new Error('model identity refresh was malformed');
            }
            if (this.getConversationIdentityRevision(conversationId) !==
                identityRevision) {
                return false;
            }
            this.cacheCommittedModel(conversationId, parsedLlmId, details.model);
            if (conversationIdsMatch(currentConversationId, conversationId)) {
                this.applyCommittedModel(
                    parsedLlmId,
                    details.model,
                    conversationId,
                    conversationViewGeneration,
                    details.provider_health
                );
                setCurrentModelAvailability(details.llm_enabled, parsedLlmId);
            }
            return true;
        } catch (_error) {
            if (conversationIdsMatch(currentConversationId, conversationId)) {
                window.conversationModelIdentityUnknown = true;
            }
            return false;
        }
    }

    getConversationIdentityRevision(conversationId) {
        if (!this.conversationIdentityRevisions ||
            typeof this.conversationIdentityRevisions.get !== 'function') {
            this.conversationIdentityRevisions = new Map();
        }
        return this.conversationIdentityRevisions.get(String(conversationId)) || 0;
    }

    bumpConversationIdentityRevision(conversationId) {
        const key = String(conversationId);
        const next = this.getConversationIdentityRevision(key) + 1;
        this.conversationIdentityRevisions.set(key, next);
        return next;
    }

    async requestAndCacheModelUpdate(state, onlyIfEmpty = false) {
        try {
            const result = await this.requestModelUpdate(state, onlyIfEmpty);
            if (result?.updated) {
                const committedLlmId = result.llm_id || state.llmId;
                const committedModel = result.model || state.modelName;
                this.cacheCommittedModel(
                    state.conversationId,
                    committedLlmId,
                    committedModel
                );
                if (conversationIdsMatch(
                    currentConversationId,
                    state.conversationId
                )) {
                    this.applyCommittedModel(
                        committedLlmId,
                        committedModel,
                        state.conversationId,
                        conversationViewGeneration,
                        result.provider_health
                    );
                }
            }
            return result;
        } catch (error) {
            // A transport error may arrive after the server committed. Keep the
            // send barrier until /details either restores an exact identity or
            // latches this view fail-closed.
            this.invalidateCachedModel(state.conversationId);
            await this.reconcileConversationModelIdentity(state.conversationId);
            throw error;
        }
    }

    selectModel(llmId, modelName, options = {}) {
        const parsedLlmId = parseInt(llmId, 10);
        if (!currentConversationId || !Number.isInteger(parsedLlmId) || parsedLlmId <= 0) {
            this.closeDropdown();
            return Promise.resolve(false);
        }
        if (document.getElementById('send-button')?.dataset.streaming === 'true') {
            NotificationModal.warning(
                () => window.AurvekI18n.t('chat.message_progress_title'),
                () => window.AurvekI18n.t('chat.message_progress')
            );
            this.closeDropdown();
            return Promise.resolve(false);
        }

        const state = {
            conversationId: currentConversationId,
            viewGeneration: conversationViewGeneration,
            requestGeneration: ++this.requestGeneration,
            llmId: parsedLlmId,
            modelName,
            previousModel: this.currentModel,
            previousLlmId: this.currentLlmId
        };
        window.AurvekI18n.bindText(this.chatModel, 'chat.updating');

        return this.scheduleMutation(() => this.requestAndCacheModelUpdate(
            state,
            options.onlyIfEmpty === true
        )).then(async ({ value, error, isLatest }) => {
            if (error) {
                if (!isLatest || !this.isRequestCurrent(state)) return false;
                console.error('Error updating model:', error);
                this.showError(error.uiMessage || window.AurvekI18n.t('chat.model_update_error'));
                this.closeDropdown();
                return false;
            }
            if (!isLatest || !this.isRequestCurrent(state)) {
                return false;
            }
            if (!value?.updated) {
                this.closeDropdown();
                return false;
            }

            const applied = this.applyCommittedModel(
                value.llm_id || parsedLlmId,
                value.model || modelName,
                state.conversationId,
                state.viewGeneration,
                value.provider_health
            );
            if (applied) this.showSuccess();
            this.closeDropdown();
            return applied;
        });
    }

    reconcileDefaultForEmptyConversation(conversationId, viewGeneration) {
        if (typeof isCurrentConversationEmpty === 'undefined' ||
            isCurrentConversationEmpty !== true ||
            !isCurrentConversationView(conversationId, viewGeneration) ||
            this.forcedLlmId) {
            return Promise.resolve(false);
        }
        const defaultDropdown = document.getElementById('llmDropdown');
        const defaultLlmId = parseInt(defaultDropdown?.value, 10);
        if (!Number.isInteger(defaultLlmId) || defaultLlmId <= 0 ||
            (this.allowedLlms && !this.allowedLlms.map(Number).includes(defaultLlmId))) {
            return Promise.resolve(false);
        }
        const model = (window.availableModels || []).find(
            item => Number(item.id) === defaultLlmId
        );
        if (!model) return Promise.resolve(false);
        return this.selectModel(defaultLlmId, model.model, { onlyIfEmpty: true });
    }
    
    showSuccess() {
        // Briefly highlight the model selector
        this.modelSelectorContainer.style.backgroundColor = 'rgba(139, 128, 116, 0.2)';
        setTimeout(() => {
            this.modelSelectorContainer.style.backgroundColor = '';
        }, 600);
    }
    
    showError(message = null) {
        // Briefly show error state
        this.modelSelectorContainer.style.backgroundColor = 'rgba(244, 67, 54, 0.1)';
        this.chatModel.style.color = '#f44336';

        // Show error tooltip if message provided
        if (message) {
            const tooltip = document.createElement('div');
            tooltip.className = 'model-error-tooltip';
            tooltip.textContent = message;
            tooltip.style.cssText = 'position:absolute;top:100%;left:50%;transform:translateX(-50%);background:#f44336;color:#fff;padding:4px 10px;border-radius:4px;font-size:0.8rem;white-space:nowrap;z-index:1000;margin-top:4px;';
            this.modelSelectorContainer.style.position = 'relative';
            this.modelSelectorContainer.appendChild(tooltip);
            setTimeout(() => tooltip.remove(), 3000);
        }

        setTimeout(() => {
            this.modelSelectorContainer.style.backgroundColor = '';
            this.chatModel.style.color = '';
        }, 2000);
    }
    
    toggleDropdown() {
        if (this.dropdownMenu.classList.contains('show')) {
            this.closeDropdown();
        } else {
            this.openDropdown();
        }
    }
    
    openDropdown() {
        // Don't open if model is forced
        if (this.forcedLlmId) {
            return;
        }

        // Don't open if no conversation is active
        if (!currentConversationId) {
            return;
        }
        
        window.AurvekScratchpad?.closePromptMenu?.();
        this.dropdownMenu.classList.add('show');
        this.dropdownIcon.classList.add('expanded');
        
        
        
        this.updateModelDisplay(); // Ensure current model is highlighted
    }
    
    closeDropdown() {
        this.dropdownMenu.classList.remove('show');
        this.dropdownIcon.classList.remove('expanded');
    }

    applyRestrictions(forcedLlmId, hideLlmName, allowedLlms) {
        this.forcedLlmId = forcedLlmId || null;
        this.hideLlmName = hideLlmName || false;
        this.allowedLlms = (allowedLlms && Array.isArray(allowedLlms) && allowedLlms.length > 0) ? allowedLlms : null;

        if (this.forcedLlmId) {
            // Forced mode: disable selector entirely
            if (this.modelSelectorContainer) {
                this.modelSelectorContainer.style.pointerEvents = 'none';
                this.modelSelectorContainer.style.opacity = '0.6';
            }
            if (this.dropdownIcon) {
                this.dropdownIcon.style.display = 'none';
            }
            // If hide_llm_name, show the generic AI label
            if (this.hideLlmName && this.chatModel) {
                window.AurvekI18n.bindText(this.chatModel, 'chat.ai');
            }
        } else if (this.allowedLlms) {
            // Restricted mode: re-populate dropdown with only allowed models
            this.clearRestrictionStyles();
            this.populateModels(this.allowedLlms);
        } else {
            // Any mode: full access
            this.clearRestrictions();
        }
        refreshModelAvailabilityBanner();
    }

    clearRestrictions() {
        this.forcedLlmId = null;
        this.hideLlmName = false;
        this.allowedLlms = null;
        this.clearRestrictionStyles();
        this.populateModels();
    }

    clearRestrictionStyles() {
        if (this.modelSelectorContainer) {
            this.modelSelectorContainer.style.pointerEvents = '';
            this.modelSelectorContainer.style.opacity = '';
        }
        if (this.dropdownIcon) {
            this.dropdownIcon.style.display = '';
        }
    }
}

// Extension Level Selector functionality
class ExtensionSelector {
    constructor() {
        this.container = document.getElementById('extension-selector-container');
        this.currentName = document.getElementById('extension-current-name');
        this.dropdownMenu = document.getElementById('extension-dropdown-menu');
        this.dropdownContent = document.getElementById('extension-dropdown-content');
        this.dropdownIcon = document.getElementById('extension-dropdown-icon');
        this.extensions = [];
        this.currentExtensionId = null;
        this.freeSelection = true;
        this.isOpen = false;
        this.requestController = null;
        this.requestGeneration = 0;

        if (this.dropdownIcon) {
            this.dropdownIcon.addEventListener('click', (e) => {
                e.stopPropagation();
                this.toggleDropdown();
            });
            if (this.currentName) {
                this.currentName.addEventListener('click', (e) => {
                    e.stopPropagation();
                    this.toggleDropdown();
                });
            }
        }
        document.addEventListener('click', () => this.closeDropdown());
    }

    init(extensions, activeExtension, freeSelection) {
        this.extensions = extensions || [];
        this.currentExtensionId = activeExtension ? activeExtension.id : null;
        this.freeSelection = freeSelection !== false;

        if (!this.extensions.length) {
            this.hide();
            return;
        }

        this.renderDropdown();
        this.updateCurrentDisplay();
        this.show();
    }

    show() {
        if (this.container) this.container.style.display = '';
    }

    hide() {
        if (this.container) this.container.style.display = 'none';
        this.extensions = [];
        this.currentExtensionId = null;
    }

    toggleDropdown() {
        if (this.isOpen) {
            this.closeDropdown();
        } else {
            this.openDropdown();
        }
    }

    openDropdown() {
        if (this.dropdownMenu) {
            this.dropdownMenu.classList.add('show');
            this.isOpen = true;
        }
    }

    closeDropdown() {
        if (this.dropdownMenu) {
            this.dropdownMenu.classList.remove('show');
            this.isOpen = false;
        }
    }

    renderDropdown() {
        if (!this.dropdownContent) return;
        this.dropdownContent.innerHTML = '';
        this.extensions.forEach(ext => {
            const isActive = ext.id === this.currentExtensionId;
            const isDisabled = !this.freeSelection && !isActive && !this._isAdjacentLevel(ext.id);
            const item = document.createElement('div');
            item.className = 'extension-dropdown-item';
            item.dataset.extensionId = String(ext.id);
            if (isActive) item.classList.add('active');
            if (isDisabled) item.classList.add('disabled');

            const name = document.createElement('span');
            name.className = 'extension-item-name';
            name.textContent = String(ext.name || '');
            item.appendChild(name);

            if (ext.description) {
                const description = document.createElement('span');
                description.className = 'extension-item-desc';
                description.textContent = String(ext.description);
                item.appendChild(description);
            }

            if (!isDisabled) {
                item.addEventListener('click', () => this.selectExtension(ext.id));
            }
            this.dropdownContent.appendChild(item);
        });
    }

    _isAdjacentLevel(extId) {
        if (!this.currentExtensionId) return true;
        const currentIdx = this.extensions.findIndex(e => e.id === this.currentExtensionId);
        const targetIdx = this.extensions.findIndex(e => e.id === extId);
        return Math.abs(currentIdx - targetIdx) <= 1;
    }

    updateCurrentDisplay() {
        if (!this.currentName) return;
        const current = this.extensions.find(e => e.id === this.currentExtensionId);
        this.currentName.textContent = current ? current.name : window.AurvekI18n.t('chat.no_level');
    }

    cancelPendingRequest() {
        this.requestGeneration += 1;
        if (this.requestController) {
            this.requestController.abort();
            this.requestController = null;
        }
    }

    isRequestCurrent(state) {
        return this.requestGeneration === state.requestGeneration &&
            this.requestController === state.controller &&
            !state.controller.signal.aborted &&
            isCurrentConversationView(state.conversationId, state.viewGeneration);
    }

    async selectExtension(extensionId) {
        if (extensionId === this.currentExtensionId) {
            this.closeDropdown();
            return;
        }
        if (!currentConversationId) return;
        if (this.requestController) {
            this.requestController.abort();
        }
        const state = {
            conversationId: currentConversationId,
            viewGeneration: conversationViewGeneration,
            requestGeneration: ++this.requestGeneration,
            controller: new AbortController()
        };
        this.requestController = state.controller;

        try {
            const resp = await fetch(`/api/conversations/${state.conversationId}/extension`, {
                method: 'PATCH',
                headers: { 'Content-Type': 'application/json' },
                signal: state.controller.signal,
                body: JSON.stringify({ extension_id: extensionId })
            });
            if (!this.isRequestCurrent(state)) return;
            if (!resp.ok) {
                const err = await resp.json();
                if (!this.isRequestCurrent(state)) return;
                console.error('Extension switch failed:', err.detail);
                return;
            }
            await resp.json().catch(() => null);
            if (!this.isRequestCurrent(state)) return;
            this.currentExtensionId = extensionId;
            this.renderDropdown();
            this.updateCurrentDisplay();
            this.closeDropdown();
        } catch (e) {
            if (e.name === 'AbortError' || !this.isRequestCurrent(state)) return;
            console.error('Extension switch error:', e);
        } finally {
            if (this.requestController === state.controller) {
                this.requestController = null;
            }
        }
    }

    updateFromSSE(data, sourceConversationId = currentConversationId) {
        if (data && data.id && conversationIdsMatch(currentConversationId, sourceConversationId)) {
            this.currentExtensionId = data.id;
            this.renderDropdown();
            this.updateCurrentDisplay();
        }
    }
}

// Multi-AI Compare Manager
class MultiAiManager {
    constructor() {
        this.enabled = false;
        this.selectedModels = [];  // array of {llm_id, machine, model}
        this.keepActive = false;
        this.maxModels = 4;
        this.modal = null;
        this.init();
    }

    init() {
        const modalEl = document.getElementById('multiAiModal');
        if (modalEl) {
            this.modal = new bootstrap.Modal(modalEl);
        }

        document.getElementById('plus-multi-ai')?.addEventListener('click', () => {
            closePlusMenu();
            this.openModal();
        });

        document.getElementById('multi-ai-apply-btn')?.addEventListener('click', () => {
            this.apply();
        });

        document.getElementById('multi-ai-disable-btn')?.addEventListener('click', () => {
            this.disable();
        });

        document.getElementById('multi-ai-keep-active-check')?.addEventListener('change', (e) => {
            this.keepActive = e.target.checked;
        });
    }

    openModal() {
        this.populateModels();
        this.modal?.show();
    }

    populateModels() {
        const container = document.getElementById('multi-ai-model-list');
        if (!container || !window.availableModels) return;

        const forcedLlmId = window.modelSelector?.forcedLlmId;
        const allowedLlms = window.modelSelector?.allowedLlms;

        // Should not be reachable if visibility is updated correctly, but guard anyway
        if (forcedLlmId) return;

        let models = window.availableModels.filter(m =>
            m.machine !== 'GPTSub' && m.enabled !== false && m.enabled !== 0);
        if (allowedLlms) {
            models = models.filter(m => allowedLlms.includes(m.id));
        }

        // Group by machine (provider)
        const grouped = {};
        models.forEach(m => {
            if (!grouped[m.machine]) grouped[m.machine] = [];
            grouped[m.machine].push(m);
        });

        let html = '';
        const sortedMachines = Object.keys(grouped).sort((a, b) => {
            if (a === 'GPT') return -1;
            if (b === 'GPT') return 1;
            return a.localeCompare(b, window.AurvekI18n.locale);
        });

        sortedMachines.forEach(machine => {
            const safeMachine = escapeHtml(machine);
            html += `<div class="multi-ai-provider-group">`;
            html += `<div class="multi-ai-provider-header">${safeMachine}</div>`;
            grouped[machine].sort((a, b) => (a.display_name || a.model).localeCompare(b.display_name || b.model, window.AurvekI18n.locale)).forEach(model => {
                const checked = this.selectedModels.some(s => s.llm_id === model.id) ? 'checked' : '';
                const displayText = escapeHtml(String(model.display_name || model.model || ''));
                const safeModelName = escapeHtml(String(model.model || ''));
                const safeMachineName = escapeHtml(String(model.machine || ''));
                html += `
                    <label class="multi-ai-model-item">
                        <input type="checkbox" class="multi-ai-checkbox"
                               data-llm-id="${model.id}"
                               data-machine="${safeMachineName}"
                               data-model="${safeModelName}"
                               ${checked}>
                        <span class="multi-ai-model-name">${displayText}</span>
                    </label>
                `;
            });
            html += `</div>`;
        });

        container.innerHTML = html;

        container.querySelectorAll('.multi-ai-checkbox').forEach(cb => {
            cb.addEventListener('change', (e) => this.onCheckboxChange(e));
        });

        this.updateCount();
    }

    onCheckboxChange(event) {
        const checked = document.querySelectorAll('.multi-ai-checkbox:checked');
        if (checked.length > this.maxModels) {
            event.target.checked = false;
            return;
        }
        this.updateCount();
    }

    updateCount() {
        const checked = document.querySelectorAll('.multi-ai-checkbox:checked');
        const countEl = document.getElementById('multi-ai-count');
        const applyBtn = document.getElementById('multi-ai-apply-btn');

        if (countEl) countEl.textContent = checked.length;
        if (applyBtn) applyBtn.disabled = checked.length < 2;
    }

    apply() {
        const checked = document.querySelectorAll('.multi-ai-checkbox:checked');
        this.selectedModels = Array.from(checked).map(cb => ({
            llm_id: parseInt(cb.dataset.llmId, 10),
            machine: cb.dataset.machine,
            model: cb.dataset.model
        }));

        this.enabled = this.selectedModels.length >= 2;
        this.keepActive = document.getElementById('multi-ai-keep-active-check')?.checked || false;

        this.updateUI();
        this.modal?.hide();
    }

    disable() {
        this.enabled = false;
        this.selectedModels = [];
        this.keepActive = false;

        document.querySelectorAll('.multi-ai-checkbox').forEach(cb => cb.checked = false);
        const keepCheck = document.getElementById('multi-ai-keep-active-check');
        if (keepCheck) keepCheck.checked = false;

        this.updateUI();
        this.modal?.hide();
    }

    updateUI() {
        const badge = document.getElementById('multi-ai-badge');

        if (this.enabled) {
            if (badge) {
                badge.textContent = window.AurvekI18n.t('chat.ai_count', { count: this.selectedModels.length });
                badge.classList.add('active');
            }
        } else {
            if (badge) {
                badge.textContent = window.AurvekI18n.t('chat.off');
                badge.classList.remove('active');
            }
        }

        // Integrate with existing plus menu indicator dot
        updatePlusMenuIndicator();
        window.updateReasoningControl?.();
    }

    onConversationChange() {
        if (!this.keepActive) {
            this.disable();
            return;
        }

        const forcedLlmId = window.modelSelector?.forcedLlmId;
        if (forcedLlmId) {
            this.disable();
            return;
        }

        const allowedLlms = window.modelSelector?.allowedLlms;
        if (allowedLlms) {
            this.selectedModels = this.selectedModels.filter(
                m => allowedLlms.includes(m.llm_id)
            );
        }

        if (this.selectedModels.length < 2) {
            this.disable();
            return;
        }

        this.updateUI();
    }

    updateVisibility() {
        const section = document.getElementById('plus-multi-ai-section');
        if (!section) return;

        if (window.AurvekScratchpad && window.AurvekScratchpad.isActive()) {
            section.style.display = 'none';
            return;
        }

        const forcedLlmId = window.modelSelector?.forcedLlmId;
        if (forcedLlmId) {
            section.style.display = 'none';
            return;
        }

        // Hide Multi-AI when prompt forces web search (Multi-AI disables all tools)
        if (webSearchForced) {
            section.style.display = 'none';
            return;
        }

        const allowedLlms = window.modelSelector?.allowedLlms;
        if (allowedLlms && allowedLlms.length < 2) {
            section.style.display = 'none';
            return;
        }

        const multiAiCandidates = (window.availableModels || []).filter(
            m => m.machine !== 'GPTSub' && m.enabled !== false && m.enabled !== 0
        );
        const availableCount = allowedLlms
            ? multiAiCandidates.filter(m => allowedLlms.includes(m.id)).length
            : multiAiCandidates.length;

        section.style.display = availableCount >= 2 ? '' : 'none';
    }

    getModelIds() {
        return this.selectedModels.map(m => m.llm_id);
    }

    afterMessageSent() {
        if (!this.keepActive) {
            this.disable();
        }
    }
}

// Initialize model selector, extension selector, and multi-ai manager when DOM is loaded
document.addEventListener('DOMContentLoaded', function() {
    initializePromptInfoModal();
    document.getElementById('change-unavailable-model-btn')?.addEventListener('click', event => {
        event.stopPropagation();
        window.modelSelector?.openDropdown();
    });
    window.modelSelector = new ModelSelector();
    window.extensionSelector = new ExtensionSelector();
    window.multiAiManager = new MultiAiManager();
    refreshMemoryHealthBanner();
});

// Platform Mode Management Functions (generalized for WhatsApp and Telegram)
async function loadCurrentPlatformMode(conversationId, platform, voiceModeLink, textModeLink) {
    try {
        const response = await secureFetch(`/api/platform-mode/${platform}/${conversationId}`, {
            method: 'GET',
            headers: {
                'Content-Type': 'application/json',
            }
        });

        if (response && response.ok) {
            const data = await response.json();
            const currentMode = data.mode || 'text';
            updateModeCheckmarks(voiceModeLink, textModeLink, currentMode);
            return true;
        }
        return false;
    } catch (error) {
        console.error(`Error loading ${platform} mode:`, error);
        updateModeCheckmarks(voiceModeLink, textModeLink, 'text');
        return false;
    }
}

function updateModeCheckmarks(voiceModeLink, textModeLink, currentMode) {
    const voiceCheck = voiceModeLink.querySelector('.mode-check');
    const textCheck = textModeLink.querySelector('.mode-check');

    if (currentMode === 'voice') {
        if (voiceCheck) voiceCheck.style.display = 'inline';
        if (textCheck) textCheck.style.display = 'none';
    } else {
        if (voiceCheck) voiceCheck.style.display = 'none';
        if (textCheck) textCheck.style.display = 'inline';
    }
}

const changePlatformMode = withSession(async function(conversationId, platform, newMode) {
    const modeText = newMode === 'voice' ? window.AurvekI18n.t('chat.voice_mode') : window.AurvekI18n.t('chat.text_mode');

    NotificationModal.confirm(
        () => window.AurvekI18n.t('chat.mode_confirm_title'),
        () => window.AurvekI18n.t('chat.mode_confirm', { mode: modeText }),
        async function() {
            try {
                const response = await secureFetch(`/api/platform-mode/${platform}/${conversationId}`, {
                    method: 'POST',
                    headers: {
                        'Content-Type': 'application/json',
                    },
                    body: JSON.stringify({ mode: newMode })
                });

                if (response && response.ok) {
                    NotificationModal.success(() => window.AurvekI18n.t('chat.mode_changed'), () => window.AurvekI18n.t('chat.mode_success', { mode: modeText }));
                    updatePlatformModeInAllMenus(conversationId, newMode);
                } else {
                    const errorData = await response.json();
                    throw new Error(errorData.error || window.AurvekI18n.t('chat.mode_error'));
                }
            } catch (error) {
                console.error(`Error changing ${platform} mode:`, error);
                NotificationModal.error(() => window.AurvekI18n.t('chat.error'), () => window.AurvekI18n.t('chat.mode_error'));
            }
        }
    );
});

function updatePlatformModeInAllMenus(conversationId, newMode) {
    const chatElements = document.querySelectorAll(`[data-conversation-id="${conversationId}"]`);

    chatElements.forEach(chatElement => {
        const container = chatElement.querySelector('.platform-menu-container');
        if (container) {
            const allModeOptions = container.querySelectorAll('.platform-mode-option');
            let voiceModeLink = null;
            let textModeLink = null;

            allModeOptions.forEach(option => {
                const icon = option.querySelector('i');
                if (icon && icon.classList.contains('fa-microphone')) {
                    voiceModeLink = option;
                } else if (icon && icon.classList.contains('fa-keyboard')) {
                    textModeLink = option;
                }
            });

            if (voiceModeLink && textModeLink) {
                updateModeCheckmarks(voiceModeLink, textModeLink, newMode);
            }
        }
    });
}

function showPhoneRequiredModal(platform) {
    const platformName = platform.charAt(0).toUpperCase() + platform.slice(1);

    const existing = document.getElementById('phoneRequiredModal');
    if (existing) existing.remove();

    const modal = document.createElement('div');
    modal.id = 'phoneRequiredModal';
    modal.className = 'modal-overlay';
    modal.innerHTML = `
        <div class="modal-content">
            <div class="modal-header">
                <h5>${escapeHTML(window.AurvekI18n.t('chat.phone_required'))}</h5>
                <button class="modal-close" aria-label="${escapeHTML(window.AurvekI18n.t('chat.close'))}" onclick="this.closest('.modal-overlay').remove()">&times;</button>
            </div>
            <div class="modal-body">
                <p>${escapeHTML(window.AurvekI18n.t('chat.phone_required_detail', { platform: platformName }))}</p>
            </div>
            <div class="modal-footer">
                <button class="btn btn-secondary" onclick="this.closest('.modal-overlay').remove()">${escapeHTML(window.AurvekI18n.t('chat.close'))}</button>
                <a href="/settings" class="btn btn-primary">${escapeHTML(window.AurvekI18n.t('chat.go_settings'))}</a>
            </div>
        </div>
    `;
    document.body.appendChild(modal);
}

// =============================================
// Plus Menu Dropdown
// =============================================

function initPlusMenu() {
    const btn = document.getElementById('plus-menu-btn');
    const dropdown = document.getElementById('plus-menu-dropdown');
    const wrapper = document.getElementById('plus-menu-wrapper');
    if (!btn || !dropdown) return;

    // Toggle dropdown
    btn.addEventListener('click', (e) => {
        e.stopPropagation();
        if (btn.disabled) return;
        dropdown.classList.contains('show') ? closePlusMenu() : openPlusMenu();
    });

    // Close on outside click
    document.addEventListener('click', (e) => {
        if (wrapper && !wrapper.contains(e.target)) {
            closePlusMenu();
        }
    });

    // Attach files
    const attachBtn = document.getElementById('plus-attach-files');
    if (attachBtn) {
        attachBtn.addEventListener('click', () => {
            closePlusMenu();
            window.AurvekChatActions.fromControl('attachment');
        });
    }

    // Use the same recording entry point as authenticated application hosts.
    const recordBtn = document.getElementById('plus-record-audio');
    if (recordBtn) {
        recordBtn.addEventListener('click', () => {
            closePlusMenu();
            window.AurvekChatActions.fromControl('dictation');
        });
    }

    // Voice call - close dropdown (voice-call.js handles the rest via #plus-voice-call)
    const voiceBtn = document.getElementById('plus-voice-call');
    if (voiceBtn) {
        voiceBtn.addEventListener('click', () => {
            closePlusMenu();
        });
    }
}

function openPlusMenu() {
    const btn = document.getElementById('plus-menu-btn');
    const dropdown = document.getElementById('plus-menu-dropdown');
    if (btn) btn.classList.add('open');
    if (dropdown) dropdown.classList.add('show');
    // Refresh Multi-AI button visibility each time the menu opens
    window.multiAiManager?.updateVisibility();
}

function closePlusMenu() {
    const btn = document.getElementById('plus-menu-btn');
    const dropdown = document.getElementById('plus-menu-dropdown');
    if (btn) btn.classList.remove('open');
    if (dropdown) dropdown.classList.remove('show');
}

// Hide AI features section if all items inside are hidden
function updateAiSectionVisibility() {
    const section = document.getElementById('plus-ai-section');
    if (!section) return;
    const reasoningItem = document.getElementById('plus-reasoning');
    const webSearchItem = document.getElementById('plus-web-search');
    const allHidden =
        (!reasoningItem || reasoningItem.style.display === 'none') &&
        (!webSearchItem || webSearchItem.style.display === 'none');
    section.classList.toggle('hidden-section', allHidden);
}

// Show indicator dot on + button when features are active
function updatePlusMenuIndicator() {
    const btn = document.getElementById('plus-menu-btn');
    if (!btn) return;
    const reasoningSelection = getCurrentReasoningSelection();
    const hasActive = (reasoningSelection?.mode && reasoningSelection.mode !== 'default') || webSearchEnabled ||
        (window.multiAiManager?.enabled === true);
    btn.classList.toggle('has-active', hasActive);
}

// =============================================
// Reasoning Control (Plus Menu Item)
// =============================================

function initializeReasoningControl() {
    const menuItem = document.getElementById('plus-reasoning');
    const popup = document.getElementById('reasoning-popup');
    if (!menuItem || !popup) return;

    const description = document.getElementById('reasoning-description');
    const modes = document.getElementById('reasoning-modes');
    const customValue = document.getElementById('reasoning-custom-value');
    const input = document.getElementById('reasoning-budget-input');
    const applyBtn = document.getElementById('reasoning-apply');
    const badge = document.getElementById('reasoning-badge');
    const validModes = new Set([
        'default', 'off', 'auto', 'minimal', 'low', 'medium', 'high',
        'xhigh', 'max', 'custom'
    ]);
    const labels = {
        default: window.AurvekI18n.t('chat.reasoning.default'), off: window.AurvekI18n.t('chat.off'), auto: window.AurvekI18n.t('chat.reasoning.auto'),
        minimal: window.AurvekI18n.t('chat.reasoning.minimal'), low: window.AurvekI18n.t('chat.reasoning.low'), medium: window.AurvekI18n.t('chat.reasoning.medium'), high: window.AurvekI18n.t('chat.reasoning.high'),
        xhigh: window.AurvekI18n.t('chat.reasoning.xhigh'), max: window.AurvekI18n.t('chat.reasoning.max'), custom: window.AurvekI18n.t('chat.reasoning.custom')
    };

    function currentKey() {
        const multiAi = window.multiAiManager;
        if (multiAi?.enabled && multiAi.selectedModels.length >= 2) {
            const llmIds = multiAi.selectedModels
                .map(model => Number(model.llm_id))
                .filter(Number.isInteger)
                .sort((a, b) => a - b);
            if (!currentConversationId || llmIds.length < 2) return null;
            return `${currentConversationId}:multi:${llmIds.join(',')}`;
        }
        const llmId = getCurrentConversationLlmIdForUi();
        if (!currentConversationId || !llmId) return null;
        return `${currentConversationId}:${llmId}`;
    }

    function currentModelReasoning() {
        const multiAi = window.multiAiManager;
        if (multiAi?.enabled && multiAi.selectedModels.length >= 2) {
            const selectedReasoning = multiAi.selectedModels.map(selected => {
                const model = (window.availableModels || []).find(
                    item => Number(item.id) === Number(selected.llm_id)
                );
                return model?.capabilities?.reasoning;
            });
            if (selectedReasoning.some(reasoning => !reasoning)) {
                return { behavior: 'unknown', modes: [] };
            }

            const commonModes = selectedReasoning.reduce((common, reasoning, index) => {
                const modelModes = reasoning.behavior === 'configurable'
                    ? allowedReasoningModes(reasoning).filter(mode => mode !== 'custom')
                    : ['default'];
                return index === 0
                    ? modelModes
                    : common.filter(mode => modelModes.includes(mode));
            }, []);
            return { behavior: 'configurable', modes: commonModes, multi_ai: true };
        }

        const llmId = getCurrentConversationLlmIdForUi();
        const model = (window.availableModels || []).find(
            item => Number(item.id) === Number(llmId)
        );
        const reasoning = model?.capabilities?.reasoning;
        return reasoning && typeof reasoning === 'object' ? reasoning : { behavior: 'unknown' };
    }

    function hasValidCustomBudget(reasoning) {
        const budget = reasoning.budget_tokens || {};
        const min = Number.parseInt(budget.min, 10);
        const max = Number.parseInt(budget.max, 10);
        const step = Number.parseInt(budget.step ?? 1, 10);
        return Number.isInteger(min) && Number.isInteger(max) && Number.isInteger(step) &&
            min > 0 && max >= min && step > 0;
    }

    function isValidCustomBudgetValue(reasoning, value) {
        if (!hasValidCustomBudget(reasoning) || !Number.isInteger(value)) return false;
        const budget = reasoning.budget_tokens;
        const min = Number.parseInt(budget.min, 10);
        const max = Number.parseInt(budget.max, 10);
        const step = Number.parseInt(budget.step ?? 1, 10);
        return value >= min && value <= max && (value - min) % step === 0;
    }

    function allowedReasoningModes(reasoning) {
        return Array.isArray(reasoning.modes)
            ? reasoning.modes.filter(mode =>
                validModes.has(mode) && (mode !== 'custom' || hasValidCustomBudget(reasoning))
            )
            : [];
    }

    function currentSelection(reasoning = currentModelReasoning()) {
        const key = currentKey();
        const stored = key ? reasoningSelections.get(key) : null;
        const allowedModes = allowedReasoningModes(reasoning);
        if (reasoning.behavior !== 'configurable' ||
            !stored || !allowedModes.includes(stored.mode) ||
            (stored.mode === 'custom' && !isValidCustomBudgetValue(reasoning, stored.budget_tokens))) {
            return { mode: 'default' };
        }
        return stored;
    }

    function setCurrentSelection(selection) {
        const key = currentKey();
        if (key) reasoningSelections.set(key, selection);
    }

    function render() {
        const reasoning = currentModelReasoning();
        const behavior = reasoning.behavior || 'unknown';
        const selection = currentSelection(reasoning);
        const allowedModes = allowedReasoningModes(reasoning);

        menuItem.style.display = '';
        modes.replaceChildren();
        customValue.hidden = true;
        applyBtn.hidden = true;

        if (behavior === 'configurable' && allowedModes.length) {
            description.textContent = reasoning.multi_ai
                ? window.AurvekI18n.t('chat.reasoning.multi')
                : window.AurvekI18n.t('chat.reasoning.select');
            allowedModes.forEach(mode => {
                const button = document.createElement('button');
                button.type = 'button';
                button.className = 'preset-btn';
                button.textContent = labels[mode];
                button.classList.toggle('active', selection.mode === mode);
                button.addEventListener('click', () => {
                    if (mode === 'custom') {
                        const budget = selection.mode === 'custom'
                            ? selection.budget_tokens
                            : reasoning.budget_tokens.min;
                        input.value = budget;
                        setCurrentSelection({ mode, budget_tokens: budget });
                    } else {
                        setCurrentSelection({ mode });
                    }
                    render();
                });
                modes.appendChild(button);
            });
            if (selection.mode === 'custom' && allowedModes.includes('custom')) {
                const budget = selection.budget_tokens;
                input.min = String(reasoning.budget_tokens?.min);
                input.max = String(reasoning.budget_tokens?.max);
                input.step = String(reasoning.budget_tokens?.step ?? 1);
                input.value = String(budget);
                customValue.hidden = false;
                applyBtn.hidden = false;
            }
        } else if (behavior === 'fixed') {
            description.textContent = window.AurvekI18n.t('chat.reasoning.managed_detail');
        } else if (behavior === 'none') {
            description.textContent = window.AurvekI18n.t('chat.reasoning.unavailable_detail');
        } else {
            description.textContent = window.AurvekI18n.t('chat.reasoning.unknown_detail');
        }

        if (badge) {
            badge.textContent = behavior === 'configurable'
                ? (labels[selection.mode] || labels.default)
                : behavior === 'fixed' ? window.AurvekI18n.t('chat.reasoning.managed')
                : behavior === 'none' ? window.AurvekI18n.t('chat.reasoning.unavailable')
                : window.AurvekI18n.t('chat.reasoning.unknown');
            badge.classList.toggle('active', behavior === 'configurable' && selection.mode !== 'default');
        }
        updateAiSectionVisibility();
        updatePlusMenuIndicator();
    }

    // Open popup from dropdown item
    menuItem.addEventListener('click', (e) => {
        e.stopPropagation();
        closePlusMenu();
        if (popup.style.display === 'none' || window.getComputedStyle(popup).display === 'none') {
            popup.style.display = 'block';
        } else {
            popup.style.display = 'none';
        }
    });

    // Close popup when clicking outside
    document.addEventListener('click', (e) => {
        const control = document.getElementById('reasoning-control');
        if (control && !control.contains(e.target) && !menuItem.contains(e.target)) {
            popup.style.display = 'none';
        }
    });

    applyBtn.addEventListener('click', (e) => {
        e.preventDefault();
        const reasoning = currentModelReasoning();
        const budget = Number(input.value);
        if (!isValidCustomBudgetValue(reasoning, budget)) {
            input.reportValidity();
            return;
        }
        input.value = String(budget);
        setCurrentSelection({ mode: 'custom', budget_tokens: budget });
        popup.style.display = 'none';
        render();
        const originalText = applyBtn.textContent;
        applyBtn.textContent = window.AurvekI18n.t('chat.applied');
        setTimeout(() => { applyBtn.textContent = originalText; }, 1000);
    });

    window.getCurrentReasoningSelection = () => currentSelection();
    window.updateReasoningControl = render;
    render();
}

function getCurrentReasoningSelection() {
    return typeof window.getCurrentReasoningSelection === 'function'
        ? window.getCurrentReasoningSelection()
        : { mode: 'default' };
}

// =============================================
// Web Search Toggle (Plus Menu Item)
// =============================================

function initWebSearchControl(conversationId, webSearchAllowedByPrompt = null, webSearchForcedByPrompt = false) {
    const menuItem = document.getElementById('plus-web-search');
    if (!menuItem) return;

    if (!conversationId) {
        menuItem.style.display = 'none';
        updateAiSectionVisibility();
        updatePlusMenuIndicator();
        return;
    }

    webSearchAllowed = webSearchAllowedByPrompt !== null ? webSearchAllowedByPrompt : true;
    webSearchForced = webSearchForcedByPrompt;
    webSearchEnabled = typeof webSearchUserEnabled !== 'undefined' ? webSearchUserEnabled : true;

    if (webSearchForced) {
        // Prompt forces web search ON - show toggle as active but disabled
        menuItem.style.display = '';
        webSearchEnabled = true;
        updateWebSearchButtonState();
        menuItem.classList.add('forced-active');
        menuItem.style.pointerEvents = 'none';
        menuItem.style.opacity = '0.7';
        menuItem.title = window.AurvekI18n.t('chat.web_forced');
    } else if (webSearchAllowed) {
        // Normal: user can toggle
        menuItem.style.display = '';
        menuItem.classList.remove('forced-active');
        menuItem.style.pointerEvents = '';
        menuItem.style.opacity = '';
        menuItem.title = '';
        updateWebSearchButtonState();
    } else {
        // Prompt disables web search - hide toggle
        menuItem.style.display = 'none';
        menuItem.classList.remove('forced-active');
        menuItem.style.pointerEvents = '';
        menuItem.style.opacity = '';
        menuItem.title = '';
    }
    updateAiSectionVisibility();
    updatePlusMenuIndicator();
}

function updateWebSearchButtonState() {
    const toggleSwitch = document.getElementById('web-search-toggle-switch');
    if (toggleSwitch) {
        toggleSwitch.classList.toggle('active', webSearchEnabled);
    }
    updatePlusMenuIndicator();
}

async function toggleWebSearch() {
    if (!webSearchAllowed || webSearchForced) return;
    try {
        const response = await secureFetch('/api/user/web-search-toggle', {
            method: 'POST'
        });
        if (!response.ok) return;
        const data = await response.json();
        webSearchEnabled = data.web_search_enabled;
        webSearchUserEnabled = webSearchEnabled;
        updateWebSearchButtonState();
    } catch (error) {
        console.error('Error toggling web search:', error);
    }
}

function initWebSearchEventListeners() {
    const menuItem = document.getElementById('plus-web-search');
    if (menuItem) {
        menuItem.addEventListener('click', (e) => {
            e.stopPropagation(); // Keep dropdown open for toggle
            toggleWebSearch();
        });
    }
}

// Initialize on DOM ready
document.addEventListener('DOMContentLoaded', function() {
    initPlusMenu();
    initIncognitoChatControls();
    initializeReasoningControl();
    initWebSearchEventListeners();
    setTimeout(() => {
        if (window.updateReasoningControl) {
            window.updateReasoningControl();
        }
    }, 500);
});

// Make loadMessages globally accessible for voice-call.js
window.loadMessages = loadMessages;


// ---------------------------------------------------------------------------
// GranSabio Pipeline UI
// ---------------------------------------------------------------------------

/**
 * Render or update the GranSabio verbose status panel inside a bot message.
 * Creates a collapsible panel on first call, updates content on subsequent calls.
 */
function renderGranSabioStatus(messageEl, statusData) {
    let panel = messageEl.querySelector('.gransabio-panel');
    if (!panel) {
        panel = document.createElement('div');
        panel.className = 'gransabio-panel';
        panel.innerHTML = `
            <div class="gransabio-header" onclick="this.parentElement.classList.toggle('collapsed')">
                <i class="fas fa-brain"></i>
                <span class="gransabio-title">${escapeHTML(window.AurvekI18n.t('chat.gransabio.title'))}</span>
                <span class="gransabio-toggle"><i class="fas fa-chevron-down"></i></span>
            </div>
            <div class="gransabio-body"></div>
        `;
        // Insert before any existing content
        messageEl.insertBefore(panel, messageEl.firstChild);
        window.AurvekI18n.bindText(panel.querySelector('.gransabio-title'), 'chat.gransabio.title');
    }

    const body = panel.querySelector('.gransabio-body');
    const phase = statusData.phase || 'unknown';
    const phaseKeys = { generating: 'chat.gransabio.generating', qa: 'chat.gransabio.qa', scoring: 'chat.gransabio.scoring', editing: 'chat.gransabio.editing', retry: 'chat.gransabio.retry', gran_sabio: 'chat.gransabio.gran_sabio', arbiter: 'chat.gransabio.arbiter', preflight: 'chat.gransabio.preflight', status: 'chat.gransabio.status' };

    // Build status line
    const line = document.createElement('div');
    line.className = `gransabio-line gransabio-phase-${phase}`;

    let icon = 'fa-cog fa-spin';
    if (phase === 'generating') icon = 'fa-pen-nib';
    else if (phase === 'qa') icon = 'fa-check-double';
    else if (phase === 'scoring') icon = 'fa-calculator';
    else if (phase === 'editing') icon = 'fa-edit';
    else if (phase === 'retry') icon = 'fa-redo';
    else if (phase === 'gran_sabio') icon = 'fa-brain';
    else if (phase === 'arbiter') icon = 'fa-balance-scale';
    else if (phase === 'preflight') icon = 'fa-plane-departure';
    else if (phase === 'status') icon = 'fa-info-circle';

    line.innerHTML = `<i class="fas ${icon}"></i> <span class="gransabio-text"></span>`;
    window.AurvekI18n.bindText(line.querySelector('.gransabio-text'), phaseKeys[phase] || 'chat.gransabio.status');
    if (statusData.iteration && statusData.max_iterations) {
        const iteration = document.createElement('span');
        iteration.className = 'gransabio-iter';
        window.AurvekI18n.bindText(iteration, 'chat.gransabio.iteration', {
            current: statusData.iteration, max: statusData.max_iterations,
        });
        line.append(' ', iteration);
    }
    if (statusData.score !== undefined && statusData.min_score !== undefined) {
        const score = document.createElement('span');
        score.className = statusData.passed !== false ? 'gransabio-score-pass' : 'gransabio-score-fail';
        window.AurvekI18n.bindValue(score, () => {
            const format = new Intl.NumberFormat(window.AurvekI18n.locale, { minimumFractionDigits: 1, maximumFractionDigits: 1 });
            return `${format.format(statusData.score)}/${format.format(statusData.min_score)}`;
        });
        line.append(' ', score);
    }
    body.appendChild(line);

    // Keep only last 50 lines to prevent DOM bloat
    while (body.children.length > 50) {
        body.removeChild(body.firstChild);
    }
}

/**
 * Finalize the GranSabio panel: collapse, show summary line.
 */
function finalizeGranSabioStatus(messageEl, summaryData) {
    const panel = messageEl.querySelector('.gransabio-panel');
    if (!panel) return;

    // Collapse the panel
    panel.classList.add('collapsed');

    // Update header with summary
    const title = panel.querySelector('.gransabio-title');
    if (title && summaryData) {
        const approved = summaryData.approved === true;
        window.AurvekI18n.bindValue(title, () => {
            const score = summaryData.final_score != null ? new Intl.NumberFormat(window.AurvekI18n.locale, { minimumFractionDigits: 1, maximumFractionDigits: 1 }).format(summaryData.final_score) : '?';
            const iters = summaryData.iterations_used || summaryData.iterations || '?';
            const cost = summaryData.total_cost != null ? new Intl.NumberFormat(window.AurvekI18n.locale, { style: 'currency', currency: 'USD', minimumFractionDigits: 4, maximumFractionDigits: 4 }).format(summaryData.total_cost) :
                         (summaryData.api_cost != null ? new Intl.NumberFormat(window.AurvekI18n.locale, { style: 'currency', currency: 'USD', minimumFractionDigits: 4, maximumFractionDigits: 4 }).format(summaryData.api_cost) : '');
            const status = approved ? window.AurvekI18n.t('chat.gransabio.approved') : window.AurvekI18n.t('chat.gransabio.failed');
            return cost ? window.AurvekI18n.t('chat.gransabio.summary_cost', { status, score, iterations: iters, cost }) : window.AurvekI18n.t('chat.gransabio.summary', { status, score, iterations: iters });
        });
        title.classList.add(approved ? 'gransabio-approved' : 'gransabio-failed');
    }

    // Stop any spinning icons
    panel.querySelectorAll('.fa-spin').forEach(el => el.classList.remove('fa-spin'));
}
