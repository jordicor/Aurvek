const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const repoRoot = path.resolve(__dirname, '..', '..');
const chatPath = path.join(repoRoot, 'data/static/js/chat/chat.js');
const mainPath = path.join(repoRoot, 'data/static/js/chat/main.js');
const fileHandlingPath = path.join(repoRoot, 'data/static/js/chat/fileHandling.js');
const foldersPath = path.join(repoRoot, 'data/static/js/chat/folders.js');
const chatTemplatePath = path.join(repoRoot, 'templates/chat/chat.html');
const { createRuntime: createI18n } = require('../../data/static/js/common/i18n.js');
function createChatContext(context) {
    const domains = ['common', 'chat', 'chat_widgets', 'chat_ui', 'chat_errors'];
    const resources = Object.fromEntries(domains.map(domain => [domain,
        JSON.parse(fs.readFileSync(path.join(repoRoot, 'locales/en', domain + '.json'), 'utf8'))]));
    context.window ||= {};
    context.window.AurvekI18n = createI18n({ version: 1, language: 'en', locales: { en: 'en-US' }, resources: { en: resources } });
    return vm.createContext(context);
}


function extract(source, startMarker, endMarker) {
    const start = source.indexOf(startMarker);
    const end = source.indexOf(endMarker, start);
    assert.notEqual(start, -1, `Missing marker: ${startMarker}`);
    assert.notEqual(end, -1, `Missing marker: ${endMarker}`);
    return source.slice(start, end);
}

function composerFixture() {
    const source = fs.readFileSync(mainPath, 'utf8');
    const input = { value: 'Draft', events: [], dispatchEvent(event) { input.events.push(event.type); },
        addEventListener: (_, callback) => { input.keydown = callback; } };
    const button = { disabled: false, dataset: { streaming: 'false' } };
    const form = { requestSubmit() { form.requests += 1; form.onsubmit({ preventDefault() {} }); }, requests: 0 };
    const sent = [];
    const validations = [];
    const context = vm.createContext({
        window: {}, currentConversationId: 42, Event,
        document: { getElementById: id => ({ 'form-message': form, 'message-text': input, 'send-button': button })[id] },
        SessionManager: { validateSession(force) {
            assert.equal(force, true);
            return new Promise(resolve => validations.push(resolve));
        } },
        sendMessage(text) { sent.push(text); return true; },
        console: { error() {} },
    });
    vm.runInContext(extract(source,
        "document.getElementById('form-message').onsubmit = function(e)",
        "    document.addEventListener('keydown', function(event)"), context);
    vm.runInContext(extract(source,
        "document.getElementById('message-text').addEventListener('keydown', function(e)",
        '    let dragTimeout;'), context);
    const submit = () => form.onsubmit({ preventDefault() {} });
    const key = (fields = {}) => {
        let prevented = false;
        input.keydown({ key: 'Enter', shiftKey: false, isComposing: false, keyCode: 13,
            preventDefault() { prevented = true; }, ...fields });
        return prevented;
    };
    return { context, input, button, form, sent, validations, submit, key };
}

test('Enter uses native form submission and preserves Shift+Enter and IME composition', async () => {
    const h = composerFixture();
    for (const fields of [{ shiftKey: true }, { isComposing: true }, { keyCode: 229 }]) {
        assert.equal(h.key(fields), false);
    }
    assert.equal(h.form.requests, 0);
    assert.equal(h.key(), true);
    assert.equal(h.form.requests, 1);
    h.validations[0](true);
    await new Promise(setImmediate);
    assert.deepEqual(h.sent, ['Draft']);
    assert.equal(h.input.value, '');
    assert.deepEqual(h.input.events, ['input']);
});

test('Send and Enter share the session check and cannot duplicate an in-flight submission', async () => {
    const h = composerFixture();
    h.submit();
    h.key();
    assert.equal(h.validations.length, 1);
    h.validations[0](true);
    await new Promise(setImmediate);
    assert.deepEqual(h.sent, ['Draft']);
    assert.equal(h.context.window._aurvekSendValidationInFlight, false);
});

test('disabled controls and streaming do not start another message, including during session validation', async () => {
    const h = composerFixture();
    h.button.disabled = true;
    h.submit();
    h.key();
    h.button.disabled = false;
    h.button.dataset.streaming = 'true';
    h.submit();
    h.key();
    assert.equal(h.validations.length, 0);
    for (const state of ['disabled', 'streaming']) {
        const pending = composerFixture();
        pending.submit();
        if (state === 'disabled') pending.button.disabled = true;
        else pending.button.dataset.streaming = 'true';
        pending.validations[0](true);
        await new Promise(setImmediate);
        assert.deepEqual(pending.sent, []);
        assert.equal(pending.input.value, 'Draft');
    }
});

test('failed sessions and changed conversations preserve the draft, and a newer draft is not cleared', async () => {
    for (const scenario of ['invalid', 'navigation', 'new-draft']) {
        const h = composerFixture();
        h.submit();
        if (scenario === 'navigation') h.context.currentConversationId = 43;
        if (scenario === 'new-draft') h.input.value = 'Next draft';
        h.validations[0](scenario !== 'invalid');
        await new Promise(setImmediate);
        assert.equal(h.input.value, scenario === 'new-draft' ? 'Next draft' : 'Draft');
        assert.deepEqual(h.sent, scenario === 'new-draft' ? ['Draft'] : []);
        assert.equal(h.context.window._aurvekSendValidationInFlight, false);
    }
});

function loadBackgroundUpdates(source, context) {
    vm.runInContext(extract(source, 'let backgroundUpdates = null;', 'function notifyConversationChannelControls()'), context);
}

test('background delivery retries HTTP and history failures before acknowledging its cursor', async () => {
    const source = fs.readFileSync(chatPath, 'utf8');
    const timers = [];
    let requests = 0;
    let refreshes = 0;
    const context = vm.createContext({
        AbortController, TextDecoder, queueMicrotask,
        window: {applicationConversation: {id: 1}}, currentConversationId: 1, isLoading: false,
        document: {getElementById: () => ({dataset: {streaming: 'false'}})},
        conversationIdsMatch: (a, b) => String(a) === String(b),
        console: {error() {}},
        setTimeout: callback => { timers.push(callback); return timers.length; }, clearTimeout() {},
        refreshActiveConversation: async () => ++refreshes === 1 ? null : {messages: [{id: 9}]},
        fetch: async () => {
            if (++requests === 1) return {ok: false, status: 503};
            return {ok: true, body: new ReadableStream({start(controller) {
                controller.enqueue(new TextEncoder().encode('data: 9\n\n'));
            }})};
        },
    });
    loadBackgroundUpdates(source, context);
    vm.runInContext('followBackgroundUpdates(1, []);', context);
    await new Promise(setImmediate);
    assert.equal(timers.length, 1);
    void timers.shift()();
    await new Promise(setImmediate);
    assert.equal(vm.runInContext('backgroundUpdates.after', context), 0);
    assert.equal(vm.runInContext('backgroundUpdates.pending', context), true);
    assert.equal(timers.length, 1);
    void timers.shift()();
    await new Promise(setImmediate);
    assert.equal(requests, 3);
    assert.equal(refreshes, 2);
    assert.equal(vm.runInContext('backgroundUpdates.after', context), 9);
    assert.equal(vm.runInContext('backgroundUpdates.pending', context), false);
    await vm.runInContext('backgroundUpdates.reader.cancel();', context);
    vm.runInContext('stopBackgroundUpdates();', context);
});

function classList() {
    const values = new Set();
    return {
        add(...names) { names.forEach(name => values.add(name)); },
        contains(name) { return values.has(name); },
    };
}

class FakeElement {
    constructor(tagName) {
        this.tagName = tagName;
        this.children = [];
        this.classList = classList();
        this.className = '';
        this.style = {};
        this.dataset = {};
        this.textContent = '';
        this.title = '';
        this.firstChild = null;
        this.parentElement = null;
        this.innerHTMLWrites = [];
    }

    set innerHTML(value) {
        this.innerHTMLWrites.push(value);
        this.children.forEach(child => { child.parentElement = null; });
        this.children = [];
        this.firstChild = null;
    }

    get innerHTML() { return ''; }

    appendChild(child) {
        child.remove();
        child.parentElement = this;
        this.children.push(child);
        this.firstChild = this.children[0] || null;
        return child;
    }

    insertBefore(child, reference) {
        child.remove();
        child.parentElement = this;
        const index = this.children.indexOf(reference);
        this.children.splice(index < 0 ? this.children.length : index, 0, child);
        this.firstChild = this.children[0] || null;
        return child;
    }

    get firstElementChild() { return this.firstChild; }

    replaceChildren(...children) {
        this.innerHTML = '';
        children.forEach(child => this.appendChild(child));
    }

    querySelector(selector) {
        if (selector === '.prompt-info') {
            return this.children.find(child => child.classList.contains('prompt-info')) || null;
        }
        if (selector === 'img') {
            for (const child of this.children) {
                const image = child.tagName === 'img' ? child : child.querySelector(selector);
                if (image) return image;
            }
        }
        return null;
    }

    remove() {
        if (!this.parentElement) return;
        const siblings = this.parentElement.children;
        siblings.splice(siblings.indexOf(this), 1);
        this.parentElement.firstChild = siblings[0] || null;
        this.parentElement = null;
    }
}

function findByClass(root, name) {
    if (root.classList?.contains(name) || root.className.split(/\s+/).includes(name)) {
        return root;
    }
    for (const child of root.children || []) {
        const match = findByClass(child, name);
        if (match) return match;
    }
    return null;
}

test('prompt extension names are rendered as text instead of HTML', () => {
    const source = fs.readFileSync(chatPath, 'utf8');
    const showPromptInfoSource = extract(
        source,
        'function showPromptInfo()',
        '// Model Selector functionality'
    );
    const chatMessagesContainer = new FakeElement('div');
    const maliciousName = '<img src=x onerror="globalThis.pwned=true">';
    const document = {
        createElement(tagName) { return new FakeElement(tagName); },
        getElementById(id) {
            return id === 'chat-messages-container' ? chatMessagesContainer : null;
        },
    };
    const context = {
        document,
        window: {
            extensionSelector: {
                extensions: [{ id: 1, name: maliciousName }],
                currentExtensionId: 1,
            },
        },
        botname: 'Assistant',
        promptDescription: 'Safe description',
        allMessagesLoaded: true,
        botProfilePicture: '',
        botProfilePicture128: '',
        botProfilePictureFullsize: '',
        imageHandler: { showFullsize() {} },
        String,
    };
    createChatContext(context);
    vm.runInContext(showPromptInfoSource, context);
    vm.runInContext('showPromptInfo()', context);

    const pill = findByClass(chatMessagesContainer, 'extension-pill');
    assert.ok(pill);
    assert.equal(pill.textContent, maliciousName);
    assert.equal(context.pwned, undefined);
    assert.deepEqual(pill.innerHTMLWrites, []);
});

test('bot avatars keep their exact signed URLs for prompt info and voice calls', () => {
    const source = fs.readFileSync(chatPath, 'utf8');
    const showPromptInfoSource = extract(
        source,
        'function showPromptInfo()',
        '// Model Selector functionality'
    );
    const chatMessagesContainer = new FakeElement('div');
    const openedUrls = [];
    const signed32 = '/avatar_32.webp?token=signed-for-32';
    const signed128 = '/avatar_128.webp?token=signed-for-128';
    const signedFullsize = '/avatar_fullsize.webp?token=signed-for-fullsize';
    const context = {
        document: {
            createElement(tagName) { return new FakeElement(tagName); },
            getElementById(id) {
                return id === 'chat-messages-container' ? chatMessagesContainer : null;
            },
        },
        window: {},
        botname: 'Assistant',
        promptDescription: 'Description',
        allMessagesLoaded: true,
        botProfilePicture: signed32,
        botProfilePicture128: signed128,
        botProfilePictureFullsize: signedFullsize,
        imageHandler: {
            showFullsize(url) { openedUrls.push(url); },
        },
        String,
    };
    createChatContext(context);
    vm.runInContext(showPromptInfoSource, context);
    vm.runInContext('showPromptInfo()', context);

    const imageSection = findByClass(chatMessagesContainer, 'prompt-image-section');
    const avatar = imageSection.children.find(child => child.tagName === 'img');
    assert.ok(avatar);
    assert.equal(avatar.src, signed128);
    assert.equal(avatar.dataset.fullsize, signedFullsize);
    avatar.onclick();
    assert.deepEqual(openedUrls, [signedFullsize]);

    chatMessagesContainer.children = [];
    chatMessagesContainer.firstChild = null;
    context.botProfilePicture128 = '';
    context.botProfilePictureFullsize = '';
    vm.runInContext('showPromptInfo()', context);

    const fallbackSection = findByClass(chatMessagesContainer, 'prompt-image-section');
    const fallbackAvatar = fallbackSection.children.find(child => child.tagName === 'img');
    assert.equal(fallbackAvatar.src, signed32);
    assert.equal(fallbackAvatar.dataset.fullsize, signed32);

    const voiceSource = fs.readFileSync(
        path.join(repoRoot, 'data/static/js/chat/voice-call.js'),
        'utf8'
    );
    const voiceAvatarSource = extract(
        voiceSource,
        'const voiceAvatarUrl = (',
        'promptName.textContent = data.prompt_name;'
    );
    const voicePromptAvatar = new FakeElement('div');
    const voiceContext = {
        document: {
            createElement(tagName) { return new FakeElement(tagName); },
        },
        promptAvatar: voicePromptAvatar,
        data: { prompt_name: 'Assistant' },
        botProfilePicture: signed32,
        botProfilePicture128: signed128,
        botProfilePictureFullsize: signedFullsize,
    };
    createChatContext(voiceContext);
    vm.runInContext(voiceAvatarSource, voiceContext);

    const voiceAvatar = voicePromptAvatar.children.find(child => child.tagName === 'img');
    assert.ok(voiceAvatar);
    assert.equal(voiceAvatar.src, signedFullsize);
    assert.doesNotMatch(voiceAvatarSource, /\.replace\(/);

    const avatarAssignmentSource = extract(
        source,
        'botProfilePicture = conversationInfo.bot_profile_picture',
        'const sidebarEl = document.querySelector'
    );
    const assignmentContext = {
        conversationInfo: {
            bot_profile_picture: signed32,
            bot_profile_picture_128: signed128,
            bot_profile_picture_fullsize: signedFullsize,
        },
        botProfilePicture: '',
        botProfilePicture128: '',
        botProfilePictureFullsize: '',
    };
    createChatContext(assignmentContext);
    vm.runInContext(avatarAssignmentSource, assignmentContext);
    assert.equal(assignmentContext.botProfilePicture, signed32);
    assert.equal(assignmentContext.botProfilePicture128, signed128);
    assert.equal(assignmentContext.botProfilePictureFullsize, signedFullsize);

    assignmentContext.conversationInfo = {};
    vm.runInContext(avatarAssignmentSource, assignmentContext);
    assert.equal(assignmentContext.botProfilePicture, '');
    assert.equal(assignmentContext.botProfilePicture128, '');
    assert.equal(assignmentContext.botProfilePictureFullsize, '');
});

test('day labels follow local calendar dates and merge across history pages', () => {
    const context = createChatContext({ document: { createElement: tag => new FakeElement(tag) } });
    vm.runInContext(extract(fs.readFileSync(chatPath, 'utf8'),
        'function localChatDay(', 'function observeLiveChatDays('), context);
    const today = new Date(2026, 0, 2, 0, 5);
    const yesterday = new Date(2026, 0, 1, 23, 55);
    assert.equal(context.chatDayLabel(today, today), 'Today');
    assert.equal(context.chatDayLabel(yesterday, today), 'Yesterday');
    assert.equal(context.chatDayLabel(new Date(2025, 11, 31), today), 'Wednesday');
    assert.equal(context.chatDayLabel(new Date(2025, 11, 26), today), 'December 26, 2025');

    const message = date => Object.assign(new FakeElement('div'), {
        _chatDate: date,
        before(node) { this.parentElement.insertBefore(node, this); },
    });
    const recent = new FakeElement('div');
    const first = recent.appendChild(message(yesterday));
    recent.appendChild(message(today));
    context.renderChatDays(recent);
    assert.equal(recent.children.length, 4);
    const older = new FakeElement('div');
    older.appendChild(message(yesterday));
    context.renderChatDays(older, first);
    assert.deepEqual([...older.children, ...recent.children].map(node => node.tagName),
        ['time', 'div', 'div', 'time', 'div']);
});

test('paginated history shows the prompt card only at the beginning and preserves the scroll anchor', async () => {
    const source = fs.readFileSync(chatPath, 'utf8');
    const messagesContainer = new FakeElement('div');
    const avatar = { disabled: true };
    const chatWindow = { scrollTop: 0 };
    const height = element => element.classList.contains('prompt-info')
        ? 100 : element.children.length * 20;
    Object.defineProperty(chatWindow, 'scrollHeight', {
        get: () => messagesContainer.children.reduce((sum, child) => sum + height(child), 0),
    });
    const pages = [
        { messages: [{ id: 3 }, { id: 4 }], has_more: true },
        { messages: [{ id: 1 }, { id: 2 }], has_more: false },
        { messages: [{ id: 5 }, { id: 6 }], has_more: true },
    ];
    const requests = [];
    const context = {
        document: {
            createElement(tag) {
                const element = new FakeElement(tag);
                element.getBoundingClientRect = () => ({
                    top: messagesContainer.children
                        .slice(0, messagesContainer.children.indexOf(element))
                        .reduce((sum, child) => sum + height(child), 0) - chatWindow.scrollTop,
                });
                return element;
            },
            getElementById: id => ({
                'chat-messages-container': messagesContainer,
                'chat-window': chatWindow,
                'chat-title-avatar': avatar,
            })[id] || null,
            querySelector: () => null,
        },
        window: {},
        currentConversationId: 91,
        conversationViewGeneration: 2,
        isCurrentConversationView: (id, generation) => id === 91 && generation === 2,
        isLoading: false,
        allMessagesLoaded: false,
        oldestLoadedMessageId: null,
        limitMessage: 25,
        AbortController,
        disableInputControls() {},
        setIncognitoUiState() {},
        isConversationIncognitoData: () => false,
        setCurrentProviderHealth() {},
        setCurrentModelAvailability() {},
        processMessage(message, container) {
            const row = new FakeElement('div');
            row.dataset.messageId = message.id;
            container.appendChild(row);
        },
        releaseActiveMessageLoad() { context.isLoading = false; },
        async secureFetch(url) {
            requests.push(url);
            const page = pages.shift();
            return {
                ok: true,
                json: async () => ({
                    ...page,
                    conversation_info: { prompt_name: 'Assistant', prompt_description: 'About me' },
                }),
            };
        },
        console: { error: (...args) => assert.fail(args.join(' ')) },
    };
    createChatContext(context);
    vm.runInContext(extract(source, 'function showPromptInfo()', '// Model Selector functionality'), context);
    loadBackgroundUpdates(source, context);
    vm.runInContext(extract(source, 'async function loadMessages(', 'function refreshActiveConversation()'), context);

    assert.ok(await context.loadMessages(91));
    assert.equal(messagesContainer.querySelector('.prompt-info'), null);
    assert.equal(avatar.disabled, false);
    // A loaded native chat must reach its normal export confirmation, without
    // being mistaken for an application conversation with null capabilities.
    const exportConfirmations = [];
    context.NotificationModal = { confirm: title => exportConfirmations.push(title) };
    context.withSession = callback => callback;
    vm.runInContext(extract(fs.readFileSync(path.join(repoRoot, 'data/static/js/chat/utils.js'), 'utf8'),
        'function downloadPDF(', 'function serveMp3('), context);
    context.downloadPDF(91);
    context.downloadAudio(91);
    assert.equal(exportConfirmations.length, 2);
    const newestPage = messagesContainer.firstElementChild;
    chatWindow.scrollTop = 10;
    const originalAnchorTop = newestPage.getBoundingClientRect().top;

    assert.ok(await context.loadMessages(91, true));
    assert.ok(messagesContainer.firstChild.classList.contains('prompt-info'));
    assert.equal(messagesContainer.children.filter(child => child.classList.contains('prompt-info')).length, 1);
    assert.deepEqual(messagesContainer.children.slice(1)
        .flatMap(page => page.children.map(row => row.dataset.messageId)), [1, 2, 3, 4]);
    assert.equal(newestPage.getBoundingClientRect().top, originalAnchorTop);
    assert.match(requests[1], /before_id=3/);

    context.allMessagesLoaded = false;
    context.oldestLoadedMessageId = null;
    assert.ok(await context.loadMessages(91));
    assert.equal(messagesContainer.querySelector('.prompt-info'), null);
    assert.deepEqual(messagesContainer.firstChild.children.map(row => row.dataset.messageId), [5, 6]);
});

test('prompt modal preserves the inline card, previews the current fullsize avatar after closing, and blocks unavailable views', () => {
    const source = fs.readFileSync(chatPath, 'utf8');
    const messagesContainer = new FakeElement('div');
    const body = new FakeElement('div');
    const avatar = { disabled: false };
    const listeners = {};
    const openedImages = [];
    let hideCalls = 0;
    const modal = {
        addEventListener(name, callback, options) {
            listeners[name] = callback;
            if (name === 'hidden.bs.modal') assert.equal(options.once, true);
        },
    };
    const previewAfterHidden = () => {
        const callback = listeners['hidden.bs.modal'];
        delete listeners['hidden.bs.modal'];
        callback();
    };
    const context = {
        document: {
            createElement: tag => new FakeElement(tag),
            getElementById: id => ({
                'chat-messages-container': messagesContainer,
                'chat-title-avatar': avatar,
                promptInfoModal: modal,
                'prompt-info-modal-body': body,
            })[id] || null,
        },
        window: {},
        bootstrap: {
            Modal: {
                getInstance(element) {
                    assert.equal(element, modal);
                    return { hide() { hideCalls += 1; } };
                },
            },
        },
        imageHandler: {
            showFullsize(url, messageId) { openedImages.push({ url, messageId }); },
        },
        currentConversationId: 91,
        allMessagesLoaded: true,
        botname: 'First assistant',
        promptDescription: 'First description',
        botProfilePicture128: '/first_128.webp?token=first-preview',
        botProfilePictureFullsize: '/first_fullsize.webp?token=first-fullsize',
    };
    createChatContext(context);
    vm.runInContext(extract(source, 'function showPromptInfo()', '// Model Selector functionality'), context);
    context.showPromptInfo();
    const inlineCard = messagesContainer.firstChild;
    context.initializePromptInfoModal();
    const open = () => {
        let prevented = false;
        listeners['show.bs.modal']({ preventDefault() { prevented = true; } });
        return !prevented;
    };

    assert.equal(open(), true);
    assert.equal(findByClass(body, 'prompt-name').textContent, 'First assistant');
    assert.equal(messagesContainer.firstChild, inlineCard);
    assert.notEqual(body.firstChild, inlineCard);
    const firstImage = body.querySelector('img');
    assert.equal(firstImage.style.cursor, 'pointer');
    firstImage.onclick();
    assert.equal(firstImage.onclick, null);
    assert.equal(hideCalls, 1);
    assert.deepEqual(openedImages, []);
    previewAfterHidden();
    assert.deepEqual(openedImages, [{
        url: '/first_fullsize.webp?token=first-fullsize', messageId: null,
    }]);

    context.botname = 'Second assistant';
    context.promptDescription = 'Second description';
    context.botProfilePictureFullsize = '/second_fullsize.webp?token=second-fullsize';
    context.allMessagesLoaded = false;
    assert.equal(open(), true);
    assert.equal(body.children.length, 1);
    assert.equal(findByClass(body, 'prompt-name').textContent, 'Second assistant');
    assert.equal(findByClass(body, 'prompt-description').textContent, 'Second description');
    assert.equal(messagesContainer.firstChild, inlineCard);
    body.querySelector('img').onclick();
    assert.equal(hideCalls, 2);
    assert.equal(openedImages.length, 1);
    previewAfterHidden();
    assert.deepEqual(openedImages[1], {
        url: '/second_fullsize.webp?token=second-fullsize', messageId: null,
    });

    avatar.disabled = true;
    assert.equal(open(), false);
    avatar.disabled = false;
    context.currentConversationId = null;
    assert.equal(open(), false);
});

test('chat navigation and selectors guard stale asynchronous responses', () => {
    const source = fs.readFileSync(chatPath, 'utf8');

    assert.match(source, /let conversationViewGeneration = 0/);
    assert.match(source, /activeMessageLoad !== loadState/);
    assert.match(source, /!isCurrentConversationView\(conversationId, viewGeneration\)/);
    assert.match(source, /releaseActiveMessageLoad\(loadState, true\)/);
    assert.match(source, /signal: detailsController\.signal/);
    assert.match(source, /class ModelSelector[\s\S]*signal: state\.controller\.signal/);
    assert.match(source, /class ExtensionSelector[\s\S]*signal: state\.controller\.signal/);
    assert.match(source, /isCurrentConversationView\(state\.conversationId, state\.viewGeneration\)/);
    assert.match(source, /stopAudioAndCloseWebSocket\(\)/);
    assert.doesNotMatch(source, /stopAudioAndWebSocket\(\)/);
    assert.match(source, /const detailsIdentityRevision = window\.modelSelector\?\.identityRevision/);
    assert.match(source, /const detailsConversationRevision = window\.modelSelector/);
    assert.match(source, /modelIdentityStillCurrent/);
    assert.match(source, /this\.identityRevision = \(Number\.isInteger\(this\.identityRevision\)/);
    assert.match(source, /getConversationIdentityRevision\(conversationId\)/);
    assert.match(source, /bumpConversationIdentityRevision\(conversationId\)/);
});

test('bookmarks has one click handler and response-local deduplication', () => {
    const source = fs.readFileSync(chatPath, 'utf8');

    assert.equal(
        (source.match(/myBookmarksButton\.addEventListener\('click'/g) || []).length,
        1
    );
    assert.equal(
        (source.match(/else if \(e\.target.*my-bookmarks-btn/g) || []).length,
        0
    );
    assert.match(source, /const localProcessedMessageIds = new Set\(\)/);
    assert.match(source, /const bookmarksController = new AbortController\(\)/);
    assert.match(source, /activeBookmarksLoad === loadState/);
});

test('removing or restoring sent attachment A preserves attachment B and its preview', () => {
    const source = fs.readFileSync(fileHandlingPath, 'utf8');
    const fileA = { name: 'a.pdf' };
    const fileB = { name: 'b.pdf' };
    const children = [];
    const makePreview = file => {
        const preview = {
            _aurvekAttachedFile: file,
            remove() {
                const index = children.indexOf(preview);
                if (index >= 0) children.splice(index, 1);
            },
        };
        children.push(preview);
        return preview;
    };
    const first = makePreview(fileA);
    const second = makePreview(fileB);
    const previews = {
        children,
        prepend(...items) { children.unshift(...items); },
        classList: { toggle() {}, remove() {} },
    };
    const fileInput = { value: 'selected' };
    const context = {
        window: {},
        attachedFiles: [fileA, fileB],
        document: {
            getElementById(id) {
                return id === 'image-previews' ? previews : fileInput;
            },
        },
        console,
        Array,
        Set,
        WeakMap,
        Promise,
        Object,
        Math,
    };
    createChatContext(context);
    vm.runInContext(source, context);
    const detached = context.window.removeAttachedFileBatch([fileA]);

    assert.deepEqual(context.attachedFiles, [fileB]);
    assert.equal(children.length, 1);
    assert.equal(children[0]._aurvekAttachedFile, fileB);
    context.restoreAttachedFileBatch([fileA], detached);
    assert.deepEqual(context.attachedFiles, [fileA, fileB]);
    assert.deepEqual(children, [first, second]);

    const chatSource = fs.readFileSync(chatPath, 'utf8');
    assert.match(chatSource, /const outgoingFiles = Object\.freeze\(Array\.from\(/);
    assert.match(source, /const uploadBatch = Object\.freeze\(Array\.from\(files \|\| \[\]\)\)/);
    assert.doesNotMatch(chatSource, /attachedFiles\s*=\s*\[\]/);
});

test('model selector keeps provider identity when model names collide', () => {
    const source = fs.readFileSync(chatPath, 'utf8');
    const classSource = extract(source, 'class ModelSelector {', 'class ExtensionSelector {');
    const context = {
        window: {
            availableModels: [
                { id: 605, machine: 'GPT', model: 'gpt-5.6-luna' },
                { id: 817, machine: 'GPTSub', model: 'gpt-5.6-luna' },
            ],
        },
        refreshModelAvailabilityBanner() {},
    };
    createChatContext(context);
    vm.runInContext(`${classSource}; globalThis.ModelSelector = ModelSelector;`, context);

    const items = [605, 817].map(id => {
        const values = new Set();
        return {
            dataset: { llmId: String(id), model: 'gpt-5.6-luna' },
            classList: {
                add(name) { values.add(name); },
                remove(name) { values.delete(name); },
                contains(name) { return values.has(name); },
            },
        };
    });
    const selector = Object.create(context.ModelSelector.prototype);
    selector.dropdownContent = { querySelectorAll: () => items };

    selector.updateCurrentModel('gpt-5.6-luna', 817);
    assert.equal(selector.currentLlmId, 817);
    assert.equal(context.window.conversationModelIdentityUnknown, false);
    assert.equal(items[0].classList.contains('current'), false);
    assert.equal(items[1].classList.contains('current'), true);

    context.window.availableModels = [
        { id: 605, machine: 'GPT', model: 'gpt-5.6-luna' },
    ];
    selector.updateCurrentModel('gpt-5.6-luna', 817);
    assert.equal(selector.currentLlmId, 817);

    selector.updateCurrentModel('gpt-5.6-luna');
    assert.equal(selector.currentLlmId, null);
    assert.equal(context.window.conversationModelIdentityUnknown, true);
    assert.equal(items[0].classList.contains('current'), false);
    assert.equal(items[1].classList.contains('current'), false);
});

test('model changes replace provider warnings and ignore late health for the previous model', async () => {
    const source = fs.readFileSync(chatPath, 'utf8');
    const banner = { style: {} };
    const text = { textContent: '' };
    const health = {
        596: { provider: 'anthropic', provider_name: 'Claude', status: 'degraded', source: 'official_status' },
        820: { provider: 'google', provider_name: 'Gemini', status: 'healthy' },
    };
    const models = { 596: 'claude-opus-4-8', 820: 'gemini-3.8-flash' };
    const context = {
        window: {},
        currentConversationId: 91,
        conversationViewGeneration: 2,
        currentProviderHealth: null,
        conversationIdsMatch: (left, right) => String(left) === String(right),
        isCurrentConversationView: (id, generation) => id === 91 && generation === 2,
        getCurrentConversationLlmIdForUi: () => context.window.modelSelector.currentLlmId,
        setCurrentModelAvailability() {},
        document: {
            getElementById: id => ({
                'provider-health-banner': banner,
                'provider-health-banner-text': text,
            })[id] || null,
            querySelectorAll: () => [],
        },
        fetch: async (_url, options) => {
            const id = JSON.parse(options.body).llm_id;
            return { ok: true, json: async () => ({
                success: true, updated: true, llm_id: id, model: models[id], provider_health: health[id],
            }) };
        },
    };
    createChatContext(context);
    vm.runInContext(extract(source, 'function providerHealthShouldSurface(', 'function escapeProviderHealthHtml('), context);
    vm.runInContext(`${extract(source, 'class ModelSelector {', 'class ExtensionSelector {')}; globalThis.ModelSelector = ModelSelector;`, context);
    const selector = Object.create(context.ModelSelector.prototype);
    Object.assign(selector, {
        currentLlmId: 596, currentModel: models[596], requestGeneration: 0,
        chatModel: { textContent: '' },
        updateModelDisplay() {}, closeDropdown() {}, showSuccess() {},
    });
    context.window.modelSelector = selector;
    context.setCurrentProviderHealth(health[596], 596);
    assert.equal(banner.style.display, 'flex');
    assert.match(text.textContent, /Claude/);

    assert.equal(await selector.selectModel(820, models[820]), true);
    assert.equal(banner.style.display, 'none');
    assert.equal(text.textContent, '');
    context.setCurrentProviderHealth(health[596], 596);
    assert.equal(banner.style.display, 'none');

    assert.equal(await selector.selectModel(596, models[596]), true);
    assert.equal(banner.style.display, 'flex');
    assert.match(text.textContent, /Claude/);
    context.setCurrentProviderHealth(health[820], 820);
    assert.equal(banner.style.display, 'flex');
    assert.equal(selector.applyCommittedModel(820, models[820], 92, 2, health[820]), false);
    assert.match(text.textContent, /Claude/);
});

test('conversation navigation replaces provider health before the model header updates', async () => {
    const source = fs.readFileSync(chatPath, 'utf8');
    const banner = { style: {} };
    const text = { textContent: '' };
    const claude = { provider_name: 'Claude', status: 'degraded', source: 'official_status' };
    const phone = { llm_id: 817, provider_health: null };
    const whatsapp = { llm_id: 596, provider_health: claude };
    const pending = [];
    const context = {
        window: {},
        currentConversationId: 91,
        conversationViewGeneration: 0,
        currentProviderHealth: null,
        activeMessageLoad: null,
        activeBookmarksLoad: null,
        currentAbortController: null,
        conversationDetailsController: null,
        isLoading: false,
        allMessagesLoaded: false,
        oldestLoadedMessageId: null,
        limitMessage: 25,
        AbortController,
        disableInputControls() {}, enableInputControls() {},
        refreshModelAvailabilityBanner() {}, setCurrentModelAvailability() {},
        setIncognitoUiState() {}, isConversationIncognitoData: () => false,
        showPromptInfo() {},
        document: {
            createElement: tag => new FakeElement(tag),
            getElementById: id => ({
                'provider-health-banner': banner,
                'provider-health-banner-text': text,
                'chat-window': { scrollTop: 0, scrollHeight: 0 },
                'chat-messages-container': new FakeElement('div'),
            })[id] || null,
            querySelector: () => null,
            querySelectorAll: () => [],
        },
        secureFetch: () => new Promise(resolve => pending.push(info => resolve({
            ok: true,
            json: async () => ({ messages: [], has_more: true, conversation_info: info }),
        }))),
        console: { error: (...args) => assert.fail(args.join(' ')) },
    };
    createChatContext(context);
    vm.runInContext(extract(source, 'function conversationIdsMatch(', '// Auto-scroll state management'), context);
    vm.runInContext(extract(source, 'function providerHealthShouldSurface(', 'function escapeProviderHealthHtml('), context);
    vm.runInContext(extract(source, 'function getCurrentConversationLlmIdForUi()', 'function currentConversationUsesChatGptSubscription()'), context);
    loadBackgroundUpdates(source, context);
    vm.runInContext(extract(source, 'async function loadMessages(', 'function refreshActiveConversation()'), context);
    vm.runInContext(`${extract(source, 'class ModelSelector {', 'class ExtensionSelector {')}; globalThis.ModelSelector = ModelSelector;`, context);
    const selector = Object.create(context.ModelSelector.prototype);
    Object.assign(selector, {
        currentLlmId: 596, requestGeneration: 0,
        chatModel: { textContent: '' }, updateModelDisplay() {},
    });
    context.window.modelSelector = selector;
    context.setCurrentProviderHealth(claude, 596);

    function navigate(id) {
        const generation = context.beginConversationViewTransition();
        context.currentConversationId = id;
        return context.loadMessages(id, false, null, 0, generation);
    }

    const phoneLoad = navigate(92);
    pending.shift()(phone);
    assert.ok(await phoneLoad);
    assert.equal(banner.style.display, 'none');
    assert.equal(text.textContent, '');
    selector.currentLlmId = phone.llm_id;

    const whatsappLoad = navigate(91);
    pending.shift()(whatsapp);
    assert.ok(await whatsappLoad);
    assert.equal(banner.style.display, 'flex');
    assert.match(text.textContent, /Claude/);
    selector.currentLlmId = whatsapp.llm_id;

    // A slow history response must not undo a model change in the same chat.
    const historyLoad = context.loadMessages(91);
    selector.applyCommittedModel(phone.llm_id, 'gpt-5.6-luna');
    pending.shift()(whatsapp);
    assert.ok(await historyLoad);
    assert.equal(banner.style.display, 'none');

    context.setCurrentProviderHealth(claude);
    const abandonedLoad = navigate(92);
    assert.equal(banner.style.display, 'none');
    const currentLoad = navigate(91);
    pending.shift()(whatsapp);
    assert.equal(await abandonedLoad, null);
    assert.equal(banner.style.display, 'none');
    pending.shift()(phone);
    assert.ok(await currentLoad);
    assert.equal(banner.style.display, 'none');
});

test('GPTSub is an exact owned credential for API-key and balance UI', () => {
    const chatSource = fs.readFileSync(chatPath, 'utf8');
    const mainSource = fs.readFileSync(mainPath, 'utf8');
    const credentialSource = extract(
        chatSource,
        'function getCurrentConversationLlmIdForUi()',
        'const COLLAPSIBLE_LINE_THRESHOLD'
    );
    const banner = { style: {} };
    const inputContainer = {
        attributes: new Set(['data-disabled']),
        removeAttribute(name) { this.attributes.delete(name); },
        setAttribute(name) { this.attributes.add(name); },
    };
    const credentialContext = {
        window: { modelSelector: { currentLlmId: 817 } },
        currentConversationId: 2193,
        embeddedInitialConversations: [{ id: 2193, llm_id: 605 }],
        availableModels: [
            { id: 605, machine: 'GPT', model: 'gpt-5.6-luna' },
            { id: 817, machine: 'GPTSub', model: 'gpt-5.6-luna' },
        ],
        conversationIdsMatch: (left, right) => String(left) === String(right),
        document: {
            getElementById(id) {
                if (id === 'api-keys-required-banner') return banner;
                if (id === 'message-input-container') return inputContainer;
                return null;
            },
        },
        console,
    };
    createChatContext(credentialContext);
    vm.runInContext(
        `${credentialSource}; globalThis.ApiKeyManager = ApiKeyManager;`,
        credentialContext
    );
    // The production template defines these globals after chat.js loads.
    credentialContext.apiKeyMode = 'own_only';
    credentialContext.canSendMessages = false;
    credentialContext.requiresOwnKeys = true;
    credentialContext.hasOwnKeys = false;

    assert.equal(credentialContext.currentConversationUsesChatGptSubscription(), true);
    assert.equal(credentialContext.ApiKeyManager.canSendMessages(), true);
    credentialContext.ApiKeyManager.updateUI();
    assert.equal(banner.style.display, 'none');
    assert.equal(inputContainer.attributes.has('data-disabled'), false);
    credentialContext.window.modelSelector.currentLlmId = 605;
    assert.equal(credentialContext.currentConversationUsesChatGptSubscription(), false);
    assert.equal(credentialContext.ApiKeyManager.canSendMessages(), false);
    credentialContext.ApiKeyManager.updateUI();
    assert.equal(banner.style.display, 'block');
    assert.equal(inputContainer.attributes.has('data-disabled'), true);

    const balanceSource = extract(
        mainSource,
        'window.updateConversationBalanceAvailability = function',
        'function checkBalanceAndHideInput()'
    );
    const form = { style: {} };
    const warning = { style: {} };
    const balanceContext = {
        window: {
            selectedChat: null,
            currentConversationUsesChatGptSubscription: () => true,
            currentConversationApplicationFunding: () => null,
        },
        messageInputContainer: form,
        insufficientBalanceMessage: warning,
        nativeBalanceMessage: 'Insufficient balance',
        admin_view: false,
        currentConversationId: 2193,
        embeddedInitialConversations: [{ id: 2193, is_paid: false }],
        conversationIdsMatch: (left, right) => String(left) === String(right),
        hasOwnKeys: false,
        apiKeyMode: 'own_only',
        userBalance: 0,
    };
    createChatContext(balanceContext);
    vm.runInContext(balanceSource, balanceContext);

    balanceContext.window.updateConversationBalanceAvailability(false);
    assert.equal(form.style.display, 'flex');
    assert.equal(warning.style.display, 'none');

    balanceContext.window.currentConversationUsesChatGptSubscription = () => false;
    balanceContext.window.updateConversationBalanceAvailability(false);
    assert.equal(form.style.display, 'none');
    assert.equal(warning.style.display, 'block');

    balanceContext.window.currentConversationUsesChatGptSubscription = () => true;
    balanceContext.window.updateConversationBalanceAvailability(true);
    assert.equal(form.style.display, 'none');
    assert.equal(warning.style.display, 'block');

    const selectorSource = extract(
        chatSource,
        'class ModelSelector {',
        'class ExtensionSelector {'
    );
    assert.equal(
        (selectorSource.match(/updateConversationBalanceAvailability\(\)/g) || []).length,
        2
    );

    const template = fs.readFileSync(chatTemplatePath, 'utf8');
    const bannerRegion = extract(
        template,
        '<!-- API Keys Required Banner -->',
        '<!-- Locked Conversation Banner'
    );
    assert.match(bannerRegion, /id="api-keys-required-banner"/);
    assert.doesNotMatch(bannerRegion, /\{% if not can_send_messages %\}/);
});

test('shared model mutation queue serializes writes and holds the send barrier', async () => {
    const source = fs.readFileSync(mainPath, 'utf8');
    const queueSource = extract(
        source,
        "if (typeof window.enqueueConversationModelMutation !== 'function') {",
        "document.addEventListener('DOMContentLoaded'"
    );
    const context = { window: {} };
    createChatContext(context);
    vm.runInContext(queueSource, context);

    const events = [];
    let releaseFirst;
    const firstGate = new Promise(resolve => { releaseFirst = resolve; });
    const first = context.window.enqueueConversationModelMutation(async () => {
        events.push('first:start');
        await firstGate;
        events.push('first:end');
        return 'first';
    });
    const second = context.window.enqueueConversationModelMutation(async () => {
        events.push('second:start');
        events.push('second:end');
        return 'second';
    });

    await Promise.resolve();
    await Promise.resolve();
    assert.deepEqual(events, ['first:start']);
    assert.equal(context.window.conversationModelMutationPending, true);

    releaseFirst();
    const [firstResult, secondResult] = await Promise.all([first, second]);
    assert.deepEqual(events, [
        'first:start',
        'first:end',
        'second:start',
        'second:end',
    ]);
    assert.equal(firstResult.isLatest, false);
    assert.equal(secondResult.isLatest, true);
    assert.equal(context.window.conversationModelMutationPending, false);
});

test('model selector serializes a slow 817 to 605 switch and keeps 605 final', async () => {
    const mainSource = fs.readFileSync(mainPath, 'utf8');
    const chatSource = fs.readFileSync(chatPath, 'utf8');
    const queueSource = extract(
        mainSource,
        "if (typeof window.enqueueConversationModelMutation !== 'function') {",
        "document.addEventListener('DOMContentLoaded'"
    );
    const classSource = extract(
        chatSource,
        'class ModelSelector {',
        'class ExtensionSelector {'
    );
    const context = {
        window: {},
        document: {
            querySelectorAll: () => [],
            getElementById: id => id === 'send-button'
                ? { innerText: '送信', dataset: { streaming: 'false' } }
                : null,
        },
        currentConversationId: 2193,
        conversationViewGeneration: 41,
        conversationIdsMatch: (left, right) => String(left) === String(right),
        isCurrentConversationView: (conversationId, generation) =>
            conversationId === 2193 && generation === 41,
    };
    createChatContext(context);
    vm.runInContext(queueSource, context);
    vm.runInContext(`${classSource}; globalThis.ModelSelector = ModelSelector;`, context);

    let release817;
    const gate817 = new Promise(resolve => { release817 = resolve; });
    const fetchOrder = [];
    const applied = [];
    const selector = Object.create(context.ModelSelector.prototype);
    selector.requestGeneration = 0;
    selector.currentModel = 'original';
    selector.currentLlmId = 1;
    selector.chatModel = { textContent: '' };
    selector.closeDropdown = () => {};
    selector.showSuccess = () => {};
    selector.showError = () => {};
    selector.requestModelUpdate = async state => {
        fetchOrder.push(`${state.llmId}:start`);
        if (state.llmId === 817) await gate817;
        fetchOrder.push(`${state.llmId}:end`);
        return {
            success: true,
            updated: true,
            llm_id: state.llmId,
            model: 'gpt-5.6-luna',
        };
    };
    selector.applyCommittedModel = (llmId, modelName) => {
        selector.currentLlmId = Number(llmId);
        selector.currentModel = modelName;
        applied.push(Number(llmId));
        return true;
    };

    const slow817 = selector.selectModel(817, 'gpt-5.6-luna');
    await Promise.resolve();
    await Promise.resolve();
    const final605 = selector.selectModel(605, 'gpt-5.6-luna');
    assert.deepEqual(fetchOrder, ['817:start']);

    release817();
    assert.equal(await slow817, false);
    assert.equal(await final605, true);
    assert.deepEqual(fetchOrder, [
        '817:start',
        '817:end',
        '605:start',
        '605:end',
    ]);
    assert.equal(applied[0], 817);
    assert.equal(applied.at(-1), 605);
    assert.equal(selector.currentLlmId, 605);
    assert.equal(context.window.conversationModelMutationPending, false);
});

test('adding a saved incognito chat creates a sidebar anchor without reusing a message', () => {
    const source = fs.readFileSync(chatPath, 'utf8');
    const messages = new FakeElement('div');
    const firstMessage = new FakeElement('div');
    firstMessage.dataset.conversationId = '2193';
    firstMessage.textContent = 'Keep this first message';
    messages.appendChild(firstMessage);
    const sidebar = new FakeElement('div');
    const updated = [];
    const context = {
        document: {
            querySelector(selector) {
                if (selector === '[data-conversation-id="2193"]') return firstMessage;
                if (selector === '#dynamic-chats-container') return sidebar;
                return null;
            },
            createElement: tag => new FakeElement(tag),
        },
        loadedConversationIds: new Set(),
        updateSingleConversation: element => updated.push(element),
        getConversationExternalChannels: () => [],
        conversationHasExternalChannel: () => false,
        createExternalDeviceBadge: () => null,
        renderConversationName: (element, conversation, name) => { element.textContent = name; },
        createChatMenu: () => new FakeElement('div'),
        setupConversationElementListeners() {},
    };
    createChatContext(context);
    vm.runInContext(extract(
        source,
        'function addConversationElement(',
        '// Close all open chat context menus'
    ), context);

    context.addConversationElement({ id: 2193, is_incognito: false }, 'Saved chat', 2193);

    assert.deepEqual(updated, []);
    assert.equal(sidebar.children.length, 1);
    assert.equal(sidebar.firstChild.tagName, 'a');
    assert.equal(sidebar.firstChild.href, '#');
    assert.equal(sidebar.firstChild.dataset.conversationId, 2193);
    assert.notEqual(sidebar.firstChild, firstMessage);
    assert.deepEqual(messages.children, [firstMessage]);
    assert.equal(firstMessage.textContent, 'Keep this first message');
    assert.deepEqual(firstMessage.innerHTMLWrites, []);
});

test('external platform updates replace sidebar cards without deleting or reusing messages', async () => {
    const source = fs.readFileSync(chatPath, 'utf8');
    for (const includeUpdatedChat of [true, false]) {
        const messages = new FakeElement('div');
        const dynamic = new FakeElement('div');
        const external = new FakeElement('div');
        const originalMessages = [2193, 2194].map(id => {
            const message = new FakeElement('div');
            message.dataset.conversationId = String(id);
            message.textContent = `Message ${id}`;
            messages.appendChild(message);
            return message;
        });
        const oldCard = new FakeElement('a');
        oldCard.dataset.conversationId = '2193';
        oldCard.classList.add('list-group-item');
        dynamic.appendChild(oldCard);
        const updatedCards = [];
        const errors = [];
        const document = {
            createElement: tag => new FakeElement(tag),
            querySelectorAll(selector) {
                const conversationId = selector.match(/data-conversation-id="(\d+)"/)[1];
                return [...dynamic.children, ...external.children, ...messages.children].filter(element =>
                    element.dataset.conversationId === conversationId &&
                    (!selector.includes('#sidebar') || element.parentElement !== messages) &&
                    (!selector.includes('.list-group-item') || element.classList.contains('list-group-item'))
                );
            },
            querySelector(selector) {
                if (selector === '#dynamic-chats-container') return dynamic;
                if (selector === '#external-chats-container') return external;
                if (selector === '.external-section') return { style: {} };
                return this.querySelectorAll(selector)[0] || null;
            },
        };
        const context = {
            document,
            console: { error: error => errors.push(error) },
            withSession: callback => callback,
            messagingChannelMutationGenerations: { whatsapp: 0 },
            getVisibleConversationsCount: () => 1,
            mergeVisibleConversationChannel: conversation => conversation,
            secureFetch: async () => ({ json: async () => ({
                success: true,
                updatedConversations: includeUpdatedChat ? [{ id: 2193 }, { id: 2194 }] : [{ id: 2194 }],
            }) }),
            updateSingleConversation(element, conversation) {
                updatedCards.push(element);
                element.dataset.conversationId = String(conversation.id);
                element.classList.add('list-group-item');
                dynamic.appendChild(element);
                return true;
            },
            conversationHasExternalChannel: () => false,
            sortDynamicChats() {},
            updateExternalSection() {},
        };
        createChatContext(context);
        vm.runInContext(extract(
            source,
            'const toggleExternalPlatform = withSession(',
            'function getVisibleConversationsCount()'
        ), context);
        vm.runInContext("toggleExternalPlatform(2193, 'whatsapp', false)", context);
        await new Promise(resolve => setImmediate(resolve));

        assert.deepEqual(errors, []);
        assert.deepEqual(messages.children, originalMessages);
        assert.deepEqual(originalMessages.map(message => message.textContent), ['Message 2193', 'Message 2194']);
        assert.equal(oldCard.parentElement, null);
        assert.equal(updatedCards.length, includeUpdatedChat ? 2 : 1);
        assert.ok(updatedCards.every(element => element.tagName === 'a'));
        assert.ok(updatedCards.every(element => !originalMessages.includes(element)));
    }
});

function incognitoContext(secureFetch) {
    const source = fs.readFileSync(chatPath, 'utf8');
    const messages = { innerHTML: 'Existing messages', scrollTop: 125 };
    const card = { dataset: { conversationId: '2193' } };
    const storage = new Map();
    const added = [];
    const removed = [];
    const notifications = [];
    const context = {
        window: {},
        currentConversationId: 2193,
        currentConversationIncognito: true,
        incognitoSavePromise: null,
        incognitoClosePromise: null,
        loadedConversationIds: new Set([2193]),
        conversationIdsMatch: (left, right) => String(left) === String(right),
        secureFetch,
        stopReceivingStream() {},
        document: {
            getElementById: id => id === 'chat-messages-container' ? messages : null,
            querySelector: () => card,
        },
        localStorage: {
            setItem: (key, value) => storage.set(key, String(value)),
            removeItem: key => storage.delete(key),
        },
        setIncognitoUiState(value) { context.currentConversationIncognito = value; },
        addConversationElement: (...args) => added.push(args),
        removeConversationElement: id => removed.push(id),
        sortDynamicChats() {},
        notifyConversationChannelControls() {},
        updateIncognitoChatControls() {},
        NotificationModal: {
            toast: (...args) => notifications.push(args),
            error: (...args) => notifications.push(args),
        },
        console: { error() {} },
    };
    createChatContext(context);
    vm.runInContext(extract(
        source,
        'function saveCurrentIncognitoConversation()',
        'function applyUpdatedConversationCards('
    ), context);
    vm.runInContext(extract(
        source,
        'function closeCurrentIncognitoConversation()',
        'function initIncognitoChatControls()'
    ), context);
    return { context, messages, card, storage, added, removed, notifications };
}

test('saving an incognito chat preserves the open conversation and pending navigation waits for it', async () => {
    let finishSave;
    const requests = [];
    const fixture = incognitoContext((url, options) => {
        requests.push({ url, method: options.method });
        return new Promise(resolve => { finishSave = resolve; });
    });
    const { context, messages, card, storage, added, removed } = fixture;
    const savedConversation = { id: 2193, chat_name: 'Saved conversation', is_incognito: false };

    const saving = context.saveCurrentIncognitoConversation();
    assert.equal(context.saveCurrentIncognitoConversation(), saving);
    assert.equal(context.closeCurrentIncognitoConversation(), saving);
    const leaving = context.maybeCloseCurrentIncognitoBeforeLeaving();
    assert.equal(leaving, saving);
    assert.equal(context.currentConversationIncognito, true);
    assert.equal(storage.has('activeConversationId'), false);
    assert.deepEqual(added, []);

    finishSave({ ok: true, json: async () => ({ success: true, conversation: savedConversation }) });
    assert.equal(await saving, true);
    assert.equal(await leaving, true);
    assert.deepEqual(requests, [{ url: '/api/conversations/2193/incognito/save', method: 'POST' }]);
    assert.equal(context.currentConversationId, 2193);
    assert.equal(context.currentConversationIncognito, false);
    assert.deepEqual(messages, { innerHTML: 'Existing messages', scrollTop: 125 });
    assert.equal(storage.get('activeConversationId'), '2193');
    assert.equal(context.window.selectedChat, card);
    assert.deepEqual(added, [[savedConversation, 'Saved conversation', 2193]]);
    assert.deepEqual(removed, []);
    assert.equal(context.incognitoSavePromise, null);
});

test('failed incognito save or close preserves the chat and allows retry', async () => {
    for (const operation of ['saveCurrentIncognitoConversation', 'closeCurrentIncognitoConversation']) {
        const fixture = incognitoContext(async () => ({
            ok: false,
            json: async () => ({ success: false, error: 'Temporary failure' }),
        }));
        const { context, messages, added, removed, notifications } = fixture;
        assert.equal(await context[operation](), false);
        assert.equal(context.currentConversationId, 2193);
        assert.equal(context.currentConversationIncognito, true);
        assert.deepEqual(messages, { innerHTML: 'Existing messages', scrollTop: 125 });
        assert.equal(context.loadedConversationIds.has(2193), true);
        assert.deepEqual(added, []);
        assert.deepEqual(removed, []);
        assert.equal(notifications.length, 1);
        assert.equal(context.incognitoSavePromise, null);
        assert.equal(context.incognitoClosePromise, null);

        context.secureFetch = async () => ({
            ok: true,
            json: async () => ({
                success: true,
                conversation: { id: 2193, chat_name: 'Retried' },
            }),
        });
        assert.equal(await context[operation](), true);
    }
});

test('closing a chat saved in another tab keeps its messages and active identity', async () => {
    const { context, messages, removed, storage } = incognitoContext(async () => ({
        ok: true,
        json: async () => ({ success: true, already_saved: true }),
    }));
    assert.equal(await context.closeCurrentIncognitoConversation(), true);
    assert.equal(context.currentConversationId, 2193);
    assert.equal(context.currentConversationIncognito, false);
    assert.equal(storage.get('activeConversationId'), '2193');
    assert.deepEqual(messages, { innerHTML: 'Existing messages', scrollTop: 125 });
    assert.equal(context.loadedConversationIds.has(2193), true);
    assert.deepEqual(removed, []);
});

test('disabled model guidance respects assistant restrictions and clears after a replacement is committed', () => {
    const source = fs.readFileSync(chatPath, 'utf8');
    const banner = { hidden: true };
    const bannerText = { textContent: '' };
    const changeButton = { hidden: true };
    const newChatOption = { disabled: false };
    const draft = Object.freeze({ value: 'Keep this draft while I choose a model' });
    const context = {
        window: {
            availableModels: [
                { id: 41, model: 'previous-model', enabled: true },
                { id: 42, model: 'replacement-model', enabled: true },
            ],
        },
        currentConversationId: 91,
        conversationViewGeneration: 2,
        currentModelAvailability: null,
        isCurrentConversationView: (id, generation) => id === 91 && generation === 2,
        setCurrentProviderHealth() {},
        document: {
            querySelector: selector => selector === '#llmDropdown option[value="41"]' ? newChatOption : null,
            getElementById: id => ({
                'model-unavailable-banner': banner,
                'model-unavailable-text': bannerText,
                'change-unavailable-model-btn': changeButton,
                'message-text': draft,
            })[id] || null,
        },
    };
    createChatContext(context);
    vm.runInContext(extract(source, 'function isCurrentModelUnavailable()', 'function showNoChatTemplate()'), context);
    vm.runInContext(`${extract(source, 'class ModelSelector {', 'class ExtensionSelector {')}; globalThis.ModelSelector = ModelSelector;`, context);
    const selector = Object.create(context.ModelSelector.prototype);
    Object.assign(selector, {
        currentLlmId: 41,
        forcedLlmId: null,
        allowedLlms: null,
        chatModel: { textContent: '' },
        dropdownContent: { querySelectorAll: () => [] },
        cacheCommittedModel() {},
        populateModels() {},
    });
    context.window.modelSelector = selector;

    context.setCurrentModelAvailability(false, 41);
    assert.equal(context.isCurrentModelUnavailable(), true);
    assert.equal(banner.hidden, false);
    assert.match(bannerText.textContent, /choose|select/i);
    assert.equal(changeButton.hidden, false);
    assert.equal(context.window.availableModels[0].enabled, false);
    assert.equal(newChatOption.disabled, true);

    selector.forcedLlmId = 41;
    context.refreshModelAvailabilityBanner();
    assert.equal(changeButton.hidden, true);
    assert.match(bannerText.textContent, /creator|admin|owner/i);

    selector.forcedLlmId = null;
    selector.allowedLlms = [41];
    context.refreshModelAvailabilityBanner();
    assert.equal(changeButton.hidden, true);
    assert.match(bannerText.textContent, /creator|admin|owner/i);

    selector.allowedLlms = null;
    context.window.AurvekEmbed = {};
    context.refreshModelAvailabilityBanner();
    assert.equal(changeButton.hidden, true);
    delete context.window.AurvekEmbed;

    assert.equal(selector.applyCommittedModel(42, 'replacement-model'), true);
    assert.equal(context.isCurrentModelUnavailable(), false);
    assert.equal(banner.hidden, true);
    assert.equal(selector.currentLlmId, 42);
    assert.equal(context.window.availableModels[0].enabled, false);
    assert.equal(draft.value, 'Keep this draft while I choose a model');

    context.setCurrentModelAvailability(false, 41);
    assert.equal(context.isCurrentModelUnavailable(), false);
    assert.equal(banner.hidden, true);
});

test('disabled-model refusals restore the draft without overwriting another chat', () => {
    const source = fs.readFileSync(chatPath, 'utf8');
    const warnings = [];
    const context = {
        window: {
            modelSelector: { currentLlmId: 41, forcedLlmId: null, allowedLlms: null },
            availableModels: [{ id: 42, model: 'replacement-model', enabled: true }],
        },
        currentConversationId: 91,
        currentModelAvailability: null,
        NotificationModal: { warning: (...args) => warnings.push(args.map(value => typeof value === 'function' ? value() : value)) },
    };
    createChatContext(context);
    vm.runInContext(extract(source, 'function isCurrentModelUnavailable()', 'function showNoChatTemplate()'), context);

    vm.runInContext(extract(source, 'function restoreUnsentDraft()', 'function resetSendUiForActiveConversation()'), context);
    const refusalBranch = extract(source,
        "if (body?.error_code === 'model_unavailable') {",
        "if (body && ("
    );
    for (const activeId of [91, 92]) {
        const restoredDraft = { value: activeId === 91 ? '' : 'Draft in another chat', focus() {}, dispatchEvent() {} };
        const cleanup = [];
        Object.assign(context, {
            currentConversationId: activeId,
            currentModelAvailability: null,
            sendConversationId: 91,
            scratchpadTurn: null,
            expectedLlmId: 41,
            body: { error_code: 'model_unavailable', llm_id: 41 },
            messageText_raw: 'Unsent message',
            filesForRetry: [new File(['chapter'], 'pasted-text-1.txt')],
            detachedPreviews: [{}],
            persistedByServer: false,
            streamContentReceived: false,
            persistenceErrorOccurred: false,
            draftRestored: false,
            Event,
            resetSendUiForActiveConversation() {},
            restoreAttachedFileBatch(files, previews) {
                assert.equal(files, context.filesForRetry);
                assert.equal(previews, context.detachedPreviews);
                cleanup.push('files');
            },
            discardUploadedRefs: () => cleanup.push('uploaded refs'),
            removeOutgoingEcho: () => cleanup.push('temporary messages'),
            botMessageElement: null,
            restoreOutgoingAnnotations: () => cleanup.push('annotations'),
            conversationIdsMatch: (left, right) => String(left) === String(right),
            document: {
                getElementById: id => id === 'message-text' ? restoredDraft : null,
                querySelector: () => null,
            },
        });
        assert.equal(vm.runInContext(`(function () { ${refusalBranch} })()`, context), null);
        assert.deepEqual(
            cleanup,
            activeId === 91
                ? ['uploaded refs', 'temporary messages', 'files', 'annotations']
                : ['uploaded refs', 'temporary messages']
        );
        assert.equal(restoredDraft.value, activeId === 91 ? 'Unsent message' : 'Draft in another chat');
        assert.equal(context.isCurrentModelUnavailable(), activeId === 91);
        assert.doesNotMatch(warnings.at(-1)[1], /Re-attach/);
        context.restoreUnsentDraft();
        assert.equal(cleanup.filter(item => item === 'files').length, Number(activeId === 91));
    }
});

test('stream cleanup distinguishes interrupted partial turns from explicit server failures', () => {
    const source = fs.readFileSync(chatPath, 'utf8');
    for (const [partial, saved, preservePartialTurn, restore] of [
        [false, false, false, true], [true, false, true, false],
        [true, true, false, false], [true, false, false, true],
    ]) {
        const actions = [];
        const input = { value: '', style: { height: 'auto' }, focus() {},
            dispatchEvent() { this.style.height = '240px'; } };
        const context = vm.createContext({
            window: {},
            currentConversationId: 42, sendConversationId: 42, isCurrentConversationLocked: false,
            persistedByServer: saved, streamContentReceived: partial,
            draftRestored: false, detachedPreviews: ['preview'], filesForRetry: ['file'],
            messageText_raw: 'Line one\nLine two', Event,
            restoreAttachedFileBatch: () => actions.push('restore files'),
            restoreOutgoingAnnotations() {},
            discardUploadedRefs: () => actions.push('discard refs'),
            removeOutgoingEcho: () => actions.push('remove echo'),
            botMessageElement: { remove: () => actions.push('remove reply') },
            removeLoadingIndicator() {}, toggleSendButton() {},
            conversationIdsMatch: (a, b) => a === b,
            document: { getElementById: () => input, querySelector: () => ({}) },
        });
        vm.runInContext(extract(source, 'function restoreUnsentDraft()', 'function removeOutgoingEcho()'), context);
        context.cleanupFailedStream({ keepResponse: partial, preservePartialTurn });
        assert.equal(input.value, restore ? 'Line one\nLine two' : '');
        assert.equal(actions.includes('restore files'), restore);
        assert.equal(actions.includes('discard refs'), restore);
        assert.equal(actions.includes('remove echo'), restore);
        assert.equal(actions.includes('remove reply'), restore && !partial);
        assert.equal(input.style.height, restore ? '240px' : 'auto');
    }
});

test('cleanup cannot enable an expired embedded composer or steal focus from another conversation', () => {
    const source = fs.readFileSync(chatPath, 'utf8');
    let focused = 0;
    const input = { value: 'New draft\non two lines', style: { height: '100px' }, focus() { focused += 1; } };
    const button = {};
    const context = vm.createContext({
        window: { AurvekEmbed: { isExpired: () => true } },
        currentConversationId: 43, sendConversationId: 42, isCurrentConversationLocked: false,
        persistedByServer: true, streamContentReceived: true,
        removeLoadingIndicator() {}, toggleSendButton() {},
        conversationIdsMatch: (a, b) => a === b,
        document: { getElementById: () => input, querySelector: () => button },
    });
    vm.runInContext(extract(source, 'function cleanupFailedStream(', 'function removeOutgoingEcho()'), context);
    context.cleanupFailedStream();
    assert.equal(input.disabled, true);
    assert.equal(button.disabled, true);
    assert.equal(input.style.height, '100px');
    assert.equal(focused, 0);
});

test('expired-session errors preserve the session notice while network-only validation failures stay visible', async () => {
    const source = fs.readFileSync(chatPath, 'utf8').replace(/\r\n/g, '\n');
    const failure = extract(source, ".catch(error => {\n        markChatPerf('client_error'", '    return true;');
    for (const modalShown of [true, false]) {
        const notices = [];
        const cleanup = [];
        const context = vm.createContext({
            error: { code: 'session_expired' },
            window: { SessionManager: { _modalShown: modalShown }, AurvekI18n: { t: key => key } },
            streamContentReceived: false, persistedByServer: false, scratchpadTurn: null,
            markChatPerf() {}, finishChatPerf() {}, console: { error() {} },
            cleanupFailedStream: options => cleanup.push(options),
            showProviderAwareError: () => notices.push('error'),
        });
        await vm.runInContext('Promise.reject(error)' + failure, context);
        assert.equal(cleanup[0].focusInput, false);
        assert.equal(notices.length, modalShown ? 0 : 1);
    }
});

test('transport interruptions preserve partial turns but reported server errors restore them', async () => {
    const source = fs.readFileSync(chatPath, 'utf8').replace(/\r\n/g, '\n');
    const failure = extract(source, ".catch(error => {\n        markChatPerf('client_error'", '    return true;');
    for (const [partial, saveError, streamError, preserve] of [
        [false, false, false, false], [true, false, false, true],
        [true, true, false, false], [true, false, true, false],
    ]) {
        let cleanup;
        const context = vm.createContext({
            error: { name: 'AbortError' }, window: {},
            streamContentReceived: partial, persistenceErrorOccurred: saveError,
            streamErrorOccurred: streamError, persistedByServer: false, scratchpadTurn: null,
            markChatPerf() {}, finishChatPerf() {},
            cleanupFailedStream: options => { cleanup = options; },
        });
        await vm.runInContext('Promise.reject(error)' + failure, context);
        assert.equal(cleanup.preservePartialTurn, preserve);
    }
});

test('stream finalization cannot reopen a locked, expired or different conversation', () => {
    const source = fs.readFileSync(chatPath, 'utf8');
    const finalizer = extract(source, 'return readStream().then(() => {', '            if (streamSucceeded) {')
        .replace('return readStream().then(() => {', '');
    for (const [active, locked, expired, ended, enabled] of [
        [42, false, false, false, true], [42, true, false, false, false],
        [42, false, true, false, false], [43, false, false, false, false],
        [42, false, false, true, false],
    ]) {
        let focused = 0;
        const input = { value: 'Next draft', disabled: true, style: {}, focus() { focused++; } };
        const button = { disabled: true };
        const context = vm.createContext({
            window: { AurvekEmbed: { isExpired: () => expired } },
            currentConversationId: active, sendConversationId: 42,
            isCurrentConversationLocked: locked, endConversation: ended,
            removeLoadingIndicator() {}, toggleSendButton() {}, scrollTurnIntoView() {},
            conversationIdsMatch: (a, b) => a === b,
            document: { getElementById: () => input, querySelector: () => button },
        });
        vm.runInContext(extract(source, 'function resetSendUiForActiveConversation()', 'function removeOutgoingEcho()'), context);
        vm.runInContext(`(function () { ${finalizer} })()`, context);
        assert.equal(focused, Number(enabled));
        if (!ended) assert.equal(button.disabled, !enabled);
    }
});

test('message send is rejected while a model mutation is pending', () => {
    const source = fs.readFileSync(chatPath, 'utf8');
    const sendMessageSource = extract(
        source,
        'function sendMessage(',
        'function updateMessageId('
    );
    const warnings = [];
    const context = {
        window: { conversationModelMutationPending: true },
        incognitoSavePromise: null,
        incognitoClosePromise: null,
        NotificationModal: {
            warning(...args) { warnings.push(args.map(value => typeof value === 'function' ? value() : value)); },
        },
        ApiKeyManager: {
            canSendMessages() {
                throw new Error('send guard was evaluated too late');
            },
        },
    };
    createChatContext(context);
    vm.runInContext(
        `${sendMessageSource}; globalThis.sendMessage = sendMessage;`,
        context
    );

    assert.equal(context.sendMessage('must not leave the browser'), false);
    assert.deepEqual(warnings, [[
        'Model update in progress',
        'Wait for the selected AI model to finish updating before sending.',
    ]]);
});

test('message send binds the exact model id and reconciles server conflicts', () => {
    const source = fs.readFileSync(chatPath, 'utf8');
    const sendMessageSource = extract(
        source,
        'function sendMessage(',
        'function updateMessageId('
    );

    assert.match(
        sendMessageSource,
        /expectedLlmId = Number\.parseInt\(window\.modelSelector\?\.currentLlmId, 10\)/
    );
    assert.match(
        sendMessageSource,
        /formData\.append\('expected_llm_id', String\(expectedLlmId\)\)/
    );
    assert.match(sendMessageSource, /conversation_model_changed/);
    assert.match(sendMessageSource, /expected_llm_id_required/);
    assert.match(sendMessageSource, /conversationModelIdentityUnknown = true/);
    assert.match(sendMessageSource, /reconcileConversationModelIdentity/);
    assert.match(sendMessageSource, /conversation_model_changed[\s\S]*cleanupFailedStream\(\)/);
    assert.doesNotMatch(
        sendMessageSource,
        /conversation_model_changed[\s\S]{0,500}sendMessage\(/
    );
});

test('model selectors reject changes while a message is in progress', async () => {
    const chatSource = fs.readFileSync(chatPath, 'utf8');
    const mainSource = fs.readFileSync(mainPath, 'utf8');
    const classSource = extract(
        chatSource,
        'class ModelSelector {',
        'class ExtensionSelector {'
    );
    const warnings = [];
    const context = {
        window: {},
        document: {
            getElementById(id) {
                return id === 'send-button' ? { innerText: '停止', dataset: { streaming: 'true' } } : null;
            },
        },
        currentConversationId: 2193,
        conversationViewGeneration: 4,
        NotificationModal: {
            warning(...args) { warnings.push(args); },
        },
    };
    createChatContext(context);
    vm.runInContext(`${classSource}; globalThis.ModelSelector = ModelSelector;`, context);
    const selector = Object.create(context.ModelSelector.prototype);
    selector.closeDropdown = () => {};
    selector.requestModelUpdate = () => {
        throw new Error('model write must not start during a message');
    };

    assert.equal(await selector.selectModel(817, 'gpt-5.6-luna'), false);
    assert.equal(warnings.length, 1);
    assert.match(mainSource, /send-button'\)\?\.dataset.streaming === 'true'/);
    assert.match(mainSource, /e\.target\.value = committedLlmDropdownValue/);
});

test('reusing an empty chat reconciles the exact default model identity', async () => {
    const source = fs.readFileSync(chatPath, 'utf8');
    const classSource = extract(source, 'class ModelSelector {', 'class ExtensionSelector {');
    const newChatSource = extract(
        source,
        'function startNewConversation(',
        'function stopReceivingStream('
    );
    const foldersSource = fs.readFileSync(foldersPath, 'utf8');
    const selections = [];
    const context = {
        window: {
            availableModels: [
                { id: 605, machine: 'GPT', model: 'gpt-5.6-luna' },
                { id: 817, machine: 'GPTSub', model: 'gpt-5.6-luna' },
            ],
        },
        document: {
            getElementById(id) {
                return id === 'llmDropdown' ? { value: '817' } : null;
            },
        },
        currentConversationId: 2193,
        conversationViewGeneration: 41,
        isCurrentConversationEmpty: true,
        isCurrentConversationView: (conversationId, generation) =>
            conversationId === 2193 && generation === 41,
    };
    createChatContext(context);
    vm.runInContext(`${classSource}; globalThis.ModelSelector = ModelSelector;`, context);

    const selector = Object.create(context.ModelSelector.prototype);
    selector.currentLlmId = 605;
    selector.forcedLlmId = null;
    selector.allowedLlms = [605, 817];
    selector.selectModel = (...args) => {
        selections.push(args);
        return Promise.resolve(true);
    };

    assert.equal(
        await selector.reconcileDefaultForEmptyConversation(2193, 41),
        true
    );
    assert.equal(selections.length, 1);
    assert.equal(selections[0][0], 817);
    assert.equal(selections[0][1], 'gpt-5.6-luna');
    assert.equal(selections[0][2].onlyIfEmpty, true);

    assert.match(
        newChatSource,
        /isCurrentConversationEmpty[\s\S]*reconcileDefaultForEmptyConversation/
    );
    assert.match(
        foldersSource,
        /isCurrentConversationEmpty[\s\S]*reconcileDefaultForEmptyConversation/
    );
    assert.match(newChatSource, /__forceCreate/);
    assert.match(newChatSource, /if \(reused\) return true/);
    assert.match(newChatSource, /reuseLocationMatches/);
    assert.match(newChatSource, /reuseContextMatches/);
    assert.match(newChatSource, /promptId === null/);
    assert.match(newChatSource, /!currentConversationIncognito/);
    assert.match(newChatSource, /activeConversationHasExternalAccess/);
    assert.match(newChatSource, /getActiveConversationPromptId/);
    assert.match(newChatSource, /selectedPromptId === getActiveConversationPromptId\(\)/);
    assert.match(foldersSource, /__forceCreate/);
    assert.match(foldersSource, /getActiveConversationFolderId/);
    assert.match(foldersSource, /reuseLocationMatches/);
    assert.match(foldersSource, /reuseContextMatches/);
    assert.match(foldersSource, /getActiveConversationPromptId/);
    assert.doesNotMatch(
        classSource,
        /defaultLlmId === Number\(this\.currentLlmId\)/
    );
    const continueSource = extract(
        source,
        'function continueConversation(',
        'function isMyBookmarksView('
    );
    assert.doesNotMatch(
        continueSource,
        /reconcileDefaultForEmptyConversation/
    );
});

test('default model failures revert the dropdown and malformed empty updates fail closed', () => {
    const source = fs.readFileSync(mainPath, 'utf8');

    assert.match(source, /throw new Error\('Failed to update the default AI model'\)/);
    assert.match(source, /e\.target\.value = committedLlmDropdownValue/);
    assert.match(source, /data\.success !== true \|\| typeof data\.updated !== 'boolean'/);
    assert.match(source, /Empty conversation model update returned an invalid response/);
    assert.match(source, /llmDropdown\.addEventListener\('change', function\(e\)/);
    assert.doesNotMatch(
        source,
        /llmDropdown\.addEventListener\('change', withSession/
    );
});

test('folder chat keeps exact model identity and passes its payload on load', () => {
    const source = fs.readFileSync(foldersPath, 'utf8');
    const functionSource = extract(
        source,
        'function createFolderChatElement(conversation, folderId = null)',
        '// Create chat menu for folder chats'
    );
    const continueCalls = [];
    const created = [];
    const document = {
        createElement(tagName) {
            const element = new FakeElement(tagName);
            element.listeners = {};
            element.attributes = {};
            element.setAttribute = (name, value) => {
                element.attributes[name] = value;
            };
            element.addEventListener = (name, listener) => {
                element.listeners[name] = listener;
            };
            created.push(element);
            return element;
        },
        querySelectorAll() { return []; },
    };
    const conversation = {
        id: 2193,
        chat_name: 'Exact identity',
        start_date: '2026-08-15T00:00:00Z',
        last_activity: '2026-08-15T00:00:00Z',
        machine: 'GPTSub',
        llm_model: 'gpt-5.6-luna',
        llm_id: 817,
        prompt_id: 19,
    };
    const context = {
        document,
        window: {},
        escapeHTML: value => value,
        createChatMenuForFolder: () => new FakeElement('menu'),
        handleDragStart() {},
        handleDragEnd() {},
        continueConversation: (...args) => continueCalls.push(args),
        Date,
    };
    createChatContext(context);
    vm.runInContext(
        `${functionSource}; globalThis.createFolderChatElement = createFolderChatElement;`,
        context
    );

    const element = context.createFolderChatElement(conversation, 42);
    assert.equal(element.dataset.llmId, '817');
    assert.equal(element.dataset.llmModel, 'gpt-5.6-luna');
    assert.equal(element.dataset.machine, 'GPTSub');
    assert.equal(element.dataset.folderId, '42');
    assert.equal(element.dataset.promptId, '19');

    element.listeners.click({ target: { closest: () => null } });
    assert.equal(continueCalls.length, 1);
    assert.equal(continueCalls[0][0], 2193);
    assert.equal(continueCalls[0][2], 'GPTSub');
    assert.equal(continueCalls[0][5], conversation);
});

test('renaming selects the full title and preserves Japanese composition and the chat draft', () => {
    const source = fs.readFileSync(chatPath, 'utf8');
    let restored = false;
    const title = { textContent: 'Long title '.repeat(11).trim(), replaceWith() {} };
    const input = Object.assign(new FakeElement('input'), {
        focus() {}, setAttribute() {},
        select() { this.selection = this.value; },
        addEventListener(type, handler) { this[type] = handler; },
        replaceWith(element) { restored = element === title; },
    });
    const context = createChatContext({
        document: {
            querySelector: () => ({ querySelector: () => title }),
            createElement: () => input, addEventListener() {}, removeEventListener() {},
        },
        withSession: fn => fn, closeAllChatMenus() {},
    });
    vm.runInContext(extract(source, 'const renameConversation =', 'function createMenuLink(')
        + '\nrenameConversation(5);', context);
    assert.equal(input.selection, title.textContent);
    input.selection = '';
    const event = { preventDefault() {}, stopPropagation() { this.stopped = true; } };
    input.keydown({ ...event, key: 'ArrowUp', altKey: true });
    assert.equal(input.selection, title.textContent);
    input.keydown({ ...event, key: 'Enter', isComposing: true });
    assert.equal(restored, false);
    const escape = { ...event, key: 'Escape' };
    input.keydown(escape);
    assert.equal(escape.stopped, true);
    assert.equal(restored, true);
});

test('chat menus use one delegated outside-click listener', () => {
    const chatSource = fs.readFileSync(chatPath, 'utf8');
    const foldersSource = fs.readFileSync(foldersPath, 'utf8');
    const mainMenuSource = extract(
        chatSource,
        'function closeAllChatMenus()',
        'const renameConversation ='
    );
    const folderMenuSource = extract(
        foldersSource,
        'function createChatMenuForFolder',
        '// Delete folder handler'
    );

    assert.equal(
        (mainMenuSource.match(/document\.addEventListener\('click'/g) || []).length,
        1
    );
    assert.equal(
        (folderMenuSource.match(/document\.addEventListener\('click'/g) || []).length,
        0
    );
    assert.match(mainMenuSource, /closest\?\.\('\.chat-menu, \.chat-menu-content'\)/);
    assert.match(chatSource, /delete element\.dataset\.folderMenuEnhanced/);
});

test('sidebar updates make only conversation links draggable and leave messages untouched', () => {
    const source = fs.readFileSync(foldersPath, 'utf8');
    function item(name, inSidebar = false, listItem = false, folderItem = false) {
        const attributes = new Map();
        const listeners = [];
        return {
            name, inSidebar, listItem, folderItem, attributes, listeners,
            dataset: { conversationId: '2193' },
            style: {},
            hasAttribute: key => attributes.has(key),
            setAttribute: (key, value) => attributes.set(key, value),
            addEventListener: (type, callback) => listeners.push({ type, callback }),
        };
    }

    const existingChat = item('existing chat', true, true);
    const folderChat = item('folder chat', true, true, true);
    folderChat.setAttribute('draggable', 'true');
    folderChat.style.cursor = 'grab';
    const userMessage = item('user message');
    const assistantMessage = item('assistant message');
    const searchResult = item('search result', false, true);
    const elements = [existingChat, folderChat, userMessage, assistantMessage, searchResult];
    const container = {};
    const enhanced = [];
    let onMutation;
    const context = {
        document: {
            getElementById: id => id === 'dynamic-chats-container' ? container : null,
            querySelectorAll: selector => elements.filter(element =>
                (!selector.includes('#sidebar') || element.inSidebar) &&
                (!selector.includes('.list-group-item') || element.listItem) &&
                (!selector.includes(':not(.folder-chat-item)') || !element.folderItem)
            ),
        },
        MutationObserver: class {
            constructor(callback) { onMutation = callback; }
            observe(target) { assert.equal(target, container); }
        },
        setTimeout: callback => callback(),
        handleDragStart() {},
        handleDragEnd() {},
        enhanceExistingChatMenu: element => enhanced.push(element),
    };
    createChatContext(context);
    vm.runInContext(extract(
        source,
        'function makeChatItemsDraggable()',
        'function setupDropZones('
    ), context);
    context.makeChatItemsDraggable();

    const newChat = item('new chat', true, true);
    elements.push(newChat);
    onMutation([{ type: 'childList', addedNodes: [newChat] }]);
    onMutation([{ type: 'childList', addedNodes: [{}] }]);

    for (const chat of [existingChat, newChat]) {
        assert.equal(chat.attributes.get('draggable'), 'true');
        assert.equal(chat.style.cursor, 'grab');
        assert.deepEqual(chat.listeners.map(listener => listener.type), ['dragstart', 'dragend']);
    }
    assert.deepEqual(enhanced, [existingChat, newChat]);
    for (const element of [userMessage, assistantMessage, searchResult]) {
        assert.equal(element.hasAttribute('draggable'), false, element.name);
        assert.equal(element.hasAttribute('data-folder-menu-enhanced'), false, element.name);
        assert.deepEqual(element.style, {}, element.name);
        assert.deepEqual(element.listeners, [], element.name);
        assert.equal(element.dataset.conversationId, '2193');
    }
    assert.deepEqual(folderChat.listeners, []);
    assert.equal(folderChat.style.cursor, 'grab');
});

test('loaded folder batches receive idempotent drop handlers', () => {
    const source = fs.readFileSync(foldersPath, 'utf8');

    assert.match(source, /function loadMoreFolders\(\)[\s\S]*setupDropZones\(container\)/);
    assert.match(source, /folderItem\.hasAttribute\('data-drop-zone-ready'\)/);
    assert.match(source, /folderItem\.setAttribute\('data-drop-zone-ready', 'true'\)/);
    assert.match(source, /container\.hasAttribute\('data-drop-zone-ready'\)/);
    assert.match(source, /container\.setAttribute\('data-drop-zone-ready', 'true'\)/);
});

test('persistence SSE errors preserve streamed response content', () => {
    const source = fs.readFileSync(chatPath, 'utf8');
    const sendMessageSource = extract(
        source,
        'function sendMessage(',
        'function updateMessageId('
    );
    const persistenceBranch = extract(
        source,
        '} else if (parsedData.persistence_error === true)',
        '} else if (parsedData.error && !parsedData.multi_ai_error)'
    );

    assert.match(sendMessageSource, /let persistenceErrorOccurred = false/);
    assert.match(persistenceBranch, /persistenceErrorOccurred = true/);
    assert.match(persistenceBranch, /copyIcon\.style\.display = 'inline'/);
    assert.match(persistenceBranch, /message-persistence-warning/);
    assert.match(persistenceBranch, /botMessageParagraph\.appendChild\(warningEl\)/);
    assert.match(persistenceBranch, /NotificationModal\.warning\(\(\) => window\.AurvekI18n\.t\('chat\.unsaved_response'/);
    assert.doesNotMatch(persistenceBranch, /innerHTML\s*=/);
    assert.doesNotMatch(persistenceBranch, /textContent\s*=\s*''/);
    assert.doesNotMatch(persistenceBranch, /streamSucceeded\s*=\s*true/);

    const finish = extract(sendMessageSource, 'function finishStream()', 'function readStream()');
    assert.match(finish, /if \(persistenceErrorOccurred[\s\S]*cleanupFailedStream\(\{ keepResponse: true \}\);[\s\S]*return;[\s\S]*streamSucceeded = true;/);
    assert.match(sendMessageSource, /if \(done\) return finishStream\(\);/);
    assert.match(sendMessageSource, /if \(data === '\[DONE\]'\) return finishStream\(\);/);
    assert.match(sendMessageSource, /if \(streamSucceeded\) \{/);
});

test('provider error after streamed content keeps the visible answer', () => {
    const source = fs.readFileSync(chatPath, 'utf8');
    const errorBranch = extract(
        source,
        '} else if (parsedData.error && !parsedData.multi_ai_error)',
        '} else if (parsedData.video_content && botMessageParagraph)'
    ).replace('} else if', 'if') + '}';
    const paragraph = new FakeElement('div');
    const answer = new FakeElement('span');
    answer.textContent = 'Respuesta parcial';
    paragraph.appendChild(answer);
    const context = {
        parsedData: { error: 'OpenRouter unexpected error. Please try again.' },
        botMessageParagraph: paragraph,
        botMessageText: 'Respuesta parcial',
        streamContentReceived: true,
        streamErrorOccurred: false,
        multiAiCarousel: null,
        pdfTooLargeError: null,
        window: { AurvekEmbed: null, AurvekI18n: { t: key => key } },
        document: { createElement: tag => {
            const element = new FakeElement(tag);
            element.setAttribute = () => {};
            return element;
        } },
        console: { error() {} },
        showProviderAwareError() {},
        setCurrentProviderHealth() {},
    };

    vm.runInNewContext(`for (const item of [1]) { ${errorBranch} }`, context);

    assert.equal(context.streamErrorOccurred, true);
    assert.equal(paragraph.innerHTMLWrites.length, 0);
    assert.equal(paragraph.children[0], answer);
    assert.equal(paragraph.children[1].textContent, context.parsedData.error);
    assert.match(paragraph.children[1].className, /message-stream-warning/);
});

test('chat template drops jQuery and defers ordered head dependencies', () => {
    const source = fs.readFileSync(chatTemplatePath, 'utf8');

    assert.doesNotMatch(source, /jquery/i);
    for (const dependency of [
        'bootstrap.bundle.min.js',
        'highlight.min.js',
        'languages/python.min.js',
        'pako.min.js',
        'purify.min.js',
    ]) {
        const escaped = dependency.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
        assert.match(source, new RegExp(`<script defer src="[^"]*${escaped}"`));
    }
});

test('reasoning control resolves capabilities by exact llm id', () => {
    const source = fs.readFileSync(chatPath, 'utf8');
    const template = fs.readFileSync(chatTemplatePath, 'utf8');
    const controlSource = extract(
        source,
        'function initializeReasoningControl()',
        '// Web Search Toggle (Plus Menu Item)'
    );
    const sendMessageSource = extract(
        source,
        'function sendMessage(',
        'function updateMessageId('
    );

    assert.match(controlSource, /model\?\.capabilities\?\.reasoning/);
    assert.match(controlSource, /\$\{currentConversationId\}:\$\{llmId\}/);
    assert.match(controlSource, /\$\{currentConversationId\}:multi:\$\{llmIds\.join\(','\)\}/);
    assert.match(controlSource, /filter\(mode => mode !== 'custom'\)/);
    assert.match(controlSource, /budget\.step \?\? 1/);
    assert.doesNotMatch(controlSource, /chat-model|Claude|textContent\s*\.includes/i);
    assert.match(controlSource, /mode !== 'custom' \|\| hasValidCustomBudget/);
    assert.match(sendMessageSource, /formData\.append\('reasoning_mode', reasoningSelection\.mode\)/);
    assert.match(sendMessageSource, /reasoningSelection\?\.mode === 'custom'/);
    assert.match(sendMessageSource, /formData\.append\('reasoning_budget_tokens'/);
    assert.doesNotMatch(sendMessageSource, /thinking_budget_tokens/);
    assert.match(template, /id="plus-reasoning"/);
    assert.match(template, /id="reasoning-budget-input"/);
});

test('Multi-AI excludes GPTSub and disabled models from the picker and visibility count', () => {
    const source = fs.readFileSync(chatPath, 'utf8');
    const managerSource = extract(
        source,
        'class MultiAiManager {',
        '// Initialize model selector, extension selector, and multi-ai manager'
    );
    const populateSource = extract(
        managerSource,
        '    populateModels() {',
        '    onCheckboxChange(event) {'
    );
    const visibilitySource = extract(
        managerSource,
        '    updateVisibility() {',
        '    getModelIds() {'
    );

    for (const modelSource of [populateSource, visibilitySource]) {
        assert.match(modelSource, /m\.machine !== 'GPTSub'/);
        assert.match(modelSource, /m\.enabled !== false && m\.enabled !== 0/);
    }
    assert.match(visibilitySource, /multiAiCandidates\.filter\(m => allowedLlms\.includes\(m\.id\)\)/);
});


test('embedded text uses sponsor availability with a zero personal balance', () => {
    const source = extract(fs.readFileSync(mainPath, 'utf8'),
        '    const embedConfig = window.AurvekEmbed?.config;',
        '    function checkBalanceAndHideInput()');
    for (const available of [true, false]) {
        const context = createChatContext({
            window: {AurvekEmbed: {config: {
                conversation_id: '12', application: {funding: {sponsored: true, available}}
            }}},
            currentConversationId: 12, userBalance: 0,
            messageInputContainer: {style: {}},
            insufficientBalanceMessage: {style: {}, innerHTML: ''}
        });
        context.window.AurvekI18n.bindText = () => {};
        vm.runInContext(source, context);
        context.window.updateConversationBalanceAvailability();
        assert.equal(context.messageInputContainer.style.display, available ? 'flex' : 'none');
        assert.equal(context.insufficientBalanceMessage.style.display, available ? 'none' : 'block');
    }
});

test('large pastes become TXT files only in an attachment-capable chat composer', async () => {
    const composer = {id: 'message-text', value: 'Draft', focus() {}};
    const context = createChatContext({
        Config: {can_send_files: true, max_text_files_per_message: 10}, attachedFiles: [], File,
        document: {getElementById: id => id === 'message-text' ? composer : null},
    });
    vm.runInContext(fs.readFileSync(fileHandlingPath, 'utf8'), context);
    const previews = [];
    context.appendTextAttachmentPreview = file => previews.push(file);
    async function paste(text, target = composer) {
        let prevented = false;
        await context.handlePasteEvent({
            target, preventDefault() { prevented = true; },
            clipboardData: {getData: type => type === 'text/plain' ? text : '', items: []},
        });
        return prevented;
    }
    const text = '😃'.repeat(4998) + '\n ';
    assert.equal(await paste(text.slice(0, -1)), false);
    assert.equal(await paste(text, {id: 'search'}), false);
    assert.equal(await paste(text), true);
    assert.equal(composer.value, 'Draft');
    assert.equal(previews[0], context.attachedFiles[0]);
    assert.equal(previews[0].name, 'pasted-text-1.txt');
    assert.equal(previews[0].type, 'text/plain');
    assert.equal(await previews[0].text(), text);
    context.window.currentConversationUsesChatGptSubscription = () => true;
    assert.equal(await paste(text), false);
    context.window.currentConversationUsesChatGptSubscription = () => false;
    context.window.multiAiManager = {enabled: true, selectedModels: [1, 2]};
    assert.equal(await paste(text), false);
    assert.equal(context.attachedFiles.length, 1);
});

test('a burst of long pastes keeps ten distinct texts and identifies renamed duplicates', async () => {
    const input = {id: 'message-text', focus() {}};
    const notices = [];
    const context = createChatContext({
        Config: {can_send_files: true, max_text_files_per_message: 10},
        File, attachedFiles: [],
        document: {getElementById: id => id === 'message-text' ? input : null},
        NotificationModal: {warning: (_, body) => notices.push(body())},
    });
    context.AurvekI18n = context.window.AurvekI18n;
    vm.runInContext(fs.readFileSync(fileHandlingPath, 'utf8'), context);
    const matches = [];
    context.highlightAttachedText = file => matches.push(file);
    context.appendTextAttachmentPreview = () => {};
    await Promise.all(Array.from('ABCADEFGHIJAK', letter => context.handlePasteEvent({
        target: input, preventDefault() {},
        clipboardData: {getData: () => letter.repeat(5000)},
    })));
    await context.queueSelectedFiles([new File(['B'.repeat(5000)], 'another-name.txt', {type: 'text/plain'})]);
    assert.deepEqual(matches, [context.attachedFiles[0], context.attachedFiles[0], context.attachedFiles[1]]);
    assert.equal(notices.length, 1);
    assert.match(notices[0], /10/);
    assert.equal(context.attachedFiles.length, 10);
    for (const [i, file] of context.attachedFiles.entries()) {
        assert.equal(file.name, `pasted-text-${i + 1}.txt`);
        assert.equal(await file.text(), 'ABCDEFGHIJ'[i].repeat(5000));
    }
});

test('image preparation waits for its preview and rejects unreadable files without queuing them', async () => {
    const readers = [];
    const notices = [];
    const previews = [];
    const image = new File(['image'], 'example.png', { type: 'image/png' });
    const context = createChatContext({
        Config: { can_send_files: true }, attachedFiles: [],
        document: { getElementById: id => id === 'message-text' ? { focus() {} } : null },
        FileReader: class { readAsDataURL() { readers.push(this); } },
        NotificationModal: { error: () => notices.push('error') }, console: { error() {} },
    });
    vm.runInContext(fs.readFileSync(fileHandlingPath, 'utf8'), context);
    context.maybeCompressImage = async file => file;
    context.appendImageAttachmentPreview = (file, url) => previews.push([file, url]);
    const prepared = context.queueSelectedFiles([image]);
    await new Promise(setImmediate);
    assert.equal(vm.runInContext('compressionInProgress', context), 1);
    assert.equal(context.attachedFiles.length, 0);
    readers[0].result = 'data:image/png;base64,aW1hZ2U=';
    readers[0].onload();
    await prepared;
    assert.deepEqual(previews, [[image, readers[0].result]]);
    assert.deepEqual(Array.from(context.attachedFiles), [image]);
    assert.equal(vm.runInContext('compressionInProgress', context), 0);
    const rejected = context.queueSelectedFiles([image]);
    await new Promise(setImmediate);
    readers[1].error = new Error('Unreadable image');
    readers[1].onerror();
    await rejected;
    assert.deepEqual(notices, ['error']);
    assert.equal(context.attachedFiles.length, 1);
    assert.equal(vm.runInContext('compressionInProgress', context), 0);
});

test('attachment previews render a per-item X remove button and ignore clicks while uploading', () => {
    const source = fs.readFileSync(fileHandlingPath, 'utf8');
    const makeEl = (tag) => {
        const el = {
            tagName: tag.toUpperCase(),
            className: '',
            children: [],
            attributes: {},
            listeners: {},
            disabled: false,
            parentElement: null,
            classList: {
                _set: new Set(),
                add(c) { this._set.add(c); },
                remove(c) { this._set.delete(c); },
                toggle(c, force) {
                    if (force) this._set.add(c);
                    else this._set.delete(c);
                },
                contains(c) { return this._set.has(c); },
            },
            appendChild(child) {
                child.parentElement = el;
                el.children.push(child);
                return child;
            },
            remove() {
                if (!el.parentElement) return;
                const idx = el.parentElement.children.indexOf(el);
                if (idx >= 0) el.parentElement.children.splice(idx, 1);
                el.parentElement = null;
            },
            setAttribute(k, v) { el.attributes[k] = String(v); },
            addEventListener(type, fn) { el.listeners[type] = fn; },
            querySelector(sel) {
                const cls = sel.replace(/^\./, '');
                for (const c of el.children) {
                    if (String(c.className).split(/\s+/).includes(cls)) return c;
                }
                return null;
            },
        };
        return el;
    };

    const previews = makeEl('div');
    previews.classList.add('hidden');
    const fileInput = { value: 'fakepath\\pic.png' };
    const imgFile = { name: 'shot.png', type: 'image/png', size: 120 };
    const pdfFile = { name: 'doc.pdf', type: 'application/pdf', size: 240 };
    const txtFile = { name: 'notes.txt', type: 'text/plain', size: 80 };

    const context = createChatContext({
        window: {},
        attachedFiles: [imgFile, pdfFile, txtFile],
        document: {
            createElement: makeEl,
            getElementById(id) {
                if (id === 'image-previews') return previews;
                if (id === 'chat-files') return fileInput;
                return null;
            },
        },
        console,
        Array,
        Set,
        WeakMap,
        Promise,
        Object,
        Math,
    });
    vm.runInContext(source, context);

    const imgWrap = context.window.appendImageAttachmentPreview(imgFile, 'data:image/png;base64,AA==');
    const pdfWrap = context.window.appendPdfAttachmentPreview(pdfFile);
    const txtWrap = context.window.appendTextAttachmentPreview(txtFile);

    assert.equal(previews.children.length, 3);
    assert.equal(previews.classList.contains('hidden'), false);
    for (const wrap of [imgWrap, pdfWrap, txtWrap]) {
        const btn = wrap.querySelector('.attachment-preview-remove');
        assert.ok(btn, 'expected remove X button on preview');
        assert.equal(btn.type, 'button');
        assert.equal(typeof btn.listeners.click, 'function');
    }

    // Clicking the middle PDF's X removes only pdfFile and keeps the others.
    let prevented = false;
    let stopped = false;
    pdfWrap.querySelector('.attachment-preview-remove').listeners.click({
        preventDefault() { prevented = true; },
        stopPropagation() { stopped = true; },
    });
    assert.equal(prevented, true);
    assert.equal(stopped, true);
    assert.deepEqual(context.attachedFiles, [imgFile, txtFile]);
    assert.equal(previews.children.length, 2);
    assert.equal(fileInput.value, '');
    assert.equal(previews.classList.contains('hidden'), false);

    // While uploading, clicking X is ignored and button is disabled.
    context.setAttachmentBatchUploading([imgFile], true);
    const imgBtn = imgWrap.querySelector('.attachment-preview-remove');
    assert.equal(imgBtn.disabled, true);
    imgBtn.listeners.click({ preventDefault() {}, stopPropagation() {} });
    assert.deepEqual(context.attachedFiles, [imgFile, txtFile]);

    // After upload finishes (or cancels), button re-enables and clicking removes the remaining items.
    context.setAttachmentBatchUploading([imgFile], false);
    assert.equal(imgBtn.disabled, false);
    imgBtn.listeners.click({ preventDefault() {}, stopPropagation() {} });
    txtWrap.querySelector('.attachment-preview-remove').listeners.click({ preventDefault() {}, stopPropagation() {} });
    assert.deepEqual(context.attachedFiles, []);
    assert.equal(previews.children.length, 0);
    assert.equal(previews.classList.contains('hidden'), true);
});

test('scratchpad UI renders per-user thread_number while keeping global id for routing', () => {
    const scratchpadPath = path.join(repoRoot, 'data', 'static', 'js', 'chat', 'scratchpad.js');
    const source = fs.readFileSync(scratchpadPath, 'utf8');
    assert.match(source, /function getThreadDisplayNumber\(threadId, threadObj\)/);
    assert.match(source, /badge\.textContent = `#\$\{getThreadDisplayNumber\(threadId, \{ thread_number: threadNumber \}\)\}`/);
    assert.match(source, /id: getThreadDisplayNumber\(state\.activeThreadId, cached\)/);
    assert.match(source, /article\.dataset\.threadId = String\(thread\.id\)/);
    assert.match(source, /article\.dataset\.threadNumber = String\(displayNumber\)/);
});

test('theme/language reload restores Scratchpad instead of falling back to external conversation', () => {
    const themeMgrPath = path.join(repoRoot, 'data', 'static', 'js', 'themeManager.js');
    const langPath = path.join(repoRoot, 'data', 'static', 'js', 'common', 'ui-language.js');
    const themeMgrSource = fs.readFileSync(themeMgrPath, 'utf8');
    const langSource = fs.readFileSync(langPath, 'utf8');
    const mainSource = fs.readFileSync(mainPath, 'utf8');
    const chatSource = fs.readFileSync(chatPath, 'utf8');

    // ThemeManager and ui-language persist restoreScratchpad when Scratchpad is active.
    assert.match(themeMgrSource, /window\.AurvekScratchpad\?\.isActive\?\.\(\)/);
    assert.match(themeMgrSource, /localStorage\.setItem\('restoreScratchpad', '1'\)/);
    assert.match(langSource, /root\.AurvekScratchpad\?\.isActive\?\.\(\)/);
    assert.match(langSource, /localStorage\.setItem\('restoreScratchpad', '1'\)/);
    assert.match(mainSource, /window\.__restoreScratchpadOnInit = true/);

    // Execute processConversations in VM to verify it reopens Scratchpad even when external chats exist or list is empty.
    const processFn = extract(chatSource, 'function processConversations(', 'function loadMoreConversations()');
    let scratchpadOpenCount = 0;
    let continuedIds = [];
    let startedNew = 0;
    const addedActiveIds = [];
    const context = createChatContext({
        window: {
            __restoreScratchpadOnInit: true,
            AurvekScratchpad: {
                open() {
                    scratchpadOpenCount += 1;
                    return Promise.resolve();
                },
            },
        },
        currentConversationId: 99,
        allConversationsLoaded: false,
        oldestLoadedActivity: null,
        oldestLoadedId: null,
        limit: 20,
        document: {
            getElementById() { return { style: {} }; },
            querySelector() { return null; },
        },
        addConversationElement(_conv, _name, activeId) { addedActiveIds.push(activeId); },
        conversationHasExternalChannel(conv) { return Boolean(conv.external); },
        conversationIdsMatch(a, b) { return String(a) === String(b); },
        continueConversation(id) { continuedIds.push(id); return Promise.resolve(); },
        startNewConversation() { startedNew += 1; return Promise.resolve(); },
    });
    vm.runInContext(processFn, context);

    // Case 1: sidebar has external + normal chats, scratchpad is excluded from sidebar -> must reopen Scratchpad, NOT external chat 1.
    context.processConversations([
        { id: 1, chat_name: 'WhatsApp External', external: true, last_activity: '2026-12-17 06:00:00' },
        { id: 2, chat_name: 'Normal Chat', external: false, last_activity: '2026-12-17 05:00:00' },
    ], false, true);
    assert.equal(scratchpadOpenCount, 1);
    assert.deepEqual(continuedIds, []);
    assert.deepEqual(addedActiveIds, [null, null]);
    assert.equal(context.window.__restoreScratchpadOnInit, false);

    // Case 2: brand-new user with zero normal conversations -> must reopen Scratchpad, NOT startNewConversation.
    context.window.__restoreScratchpadOnInit = true;
    context.processConversations([], false, true);
    assert.equal(scratchpadOpenCount, 2);
    assert.equal(startedNew, 0);
});

test('scratchpad prompt selector wires PATCH sync, thread auto-sync, outgoing formData, and paid-prompt balance guard', () => {
    const scratchpadPath = path.join(repoRoot, 'data', 'static', 'js', 'chat', 'scratchpad.js');
    const scratchpadSource = fs.readFileSync(scratchpadPath, 'utf8');
    const chatSource = fs.readFileSync(chatPath, 'utf8');
    const mainSource = fs.readFileSync(mainPath, 'utf8');

    assert.match(scratchpadSource, /fetchFn\('\/api\/scratchpad\/prompt', \{/);
    assert.match(scratchpadSource, /enqueueConversationModelMutation\(task\)/);
    assert.match(scratchpadSource, /selectPrompt\(threadPromptId, \{ updateDefault: false, silent: true \}\)/);
    assert.match(scratchpadSource, /selectPrompt\(state\.defaultPromptId, \{ updateDefault: false, silent: true \}\)/);
    assert.match(scratchpadSource, /promptId: state\.selectedPromptId/);
    assert.match(scratchpadSource, /isPaidPrompt: \(\) => Boolean\(state\.active && state\.conversationData\?\.is_paid\)/);
    assert.match(chatSource, /formData\.append\(\s*'scratchpad_prompt_id',\s*scratchpadTurn\.promptId === null \? 'none' : String\(scratchpadTurn\.promptId\)/);
    assert.match(chatSource, /window\.AurvekScratchpad\?\.closePromptMenu\?\.\(\)/);
    assert.match(mainSource, /window\.AurvekScratchpad\?\.isActive\?\.\(\)/);
    assert.match(mainSource, /window\.AurvekScratchpad\.isPaidPrompt\?\.\(\)/);
});
