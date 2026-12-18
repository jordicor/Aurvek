const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const repoRoot = path.resolve(__dirname, '..', '..');
const annotationsPath = path.join(repoRoot, 'data/static/js/chat/annotations.js');
const i18nPath = path.join(repoRoot, 'data/static/js/common/i18n.js');
const { createRuntime: createI18n } = require(i18nPath);

function loadLocaleDomain(lang, domain) {
    return JSON.parse(
        fs.readFileSync(path.join(repoRoot, 'locales', lang, `${domain}.json`), 'utf8')
    );
}

class MiniNode {
    constructor(nodeType, nodeName) {
        this.nodeType = nodeType;
        this.nodeName = nodeName;
        this.parentNode = null;
        this.childNodes = [];
    }

    get parentElement() {
        return this.parentNode && this.parentNode.nodeType === 1 ? this.parentNode : null;
    }

    get firstChild() {
        return this.childNodes[0] || null;
    }

    get nextSibling() {
        if (!this.parentNode) return null;
        const idx = this.parentNode.childNodes.indexOf(this);
        return idx >= 0 ? this.parentNode.childNodes[idx + 1] || null : null;
    }

    get isConnected() {
        let cur = this;
        while (cur) {
            if (cur === cur._doc?.body || cur === cur._doc?.documentElement) return true;
            cur = cur.parentNode;
        }
        return false;
    }

    remove() {
        if (!this.parentNode) return;
        const idx = this.parentNode.childNodes.indexOf(this);
        if (idx >= 0) this.parentNode.childNodes.splice(idx, 1);
        this.parentNode = null;
    }

    appendChild(child) {
        if (child.nodeType === 11) {
            const kids = child.childNodes.slice();
            kids.forEach((k) => this.appendChild(k));
            return child;
        }
        child.remove();
        child.parentNode = this;
        this.childNodes.push(child);
        return child;
    }

    append(...nodes) {
        for (const n of nodes) {
            this.appendChild(typeof n === 'string' ? this._doc.createTextNode(n) : n);
        }
    }

    insertBefore(child, ref) {
        if (!ref) return this.appendChild(child);
        if (child.nodeType === 11) {
            const kids = child.childNodes.slice();
            kids.forEach((k) => this.insertBefore(k, ref));
            return child;
        }
        child.remove();
        child.parentNode = this;
        const idx = this.childNodes.indexOf(ref);
        if (idx < 0) this.childNodes.push(child);
        else this.childNodes.splice(idx, 0, child);
        return child;
    }

    replaceChild(newNode, oldNode) {
        const idx = this.childNodes.indexOf(oldNode);
        if (idx < 0) return oldNode;
        this.insertBefore(newNode, oldNode);
        oldNode.remove();
        return oldNode;
    }

    contains(other) {
        let cur = other;
        while (cur) {
            if (cur === this) return true;
            cur = cur.parentNode;
        }
        return false;
    }

    normalize() {
        for (let i = 0; i < this.childNodes.length - 1; ) {
            const a = this.childNodes[i];
            const b = this.childNodes[i + 1];
            if (a.nodeType === 3 && b.nodeType === 3) {
                a.nodeValue += b.nodeValue;
                b.remove();
            } else {
                i += 1;
            }
        }
    }
}

class MiniText extends MiniNode {
    constructor(doc, value) {
        super(3, '#text');
        this._doc = doc;
        this.nodeValue = String(value);
    }

    get textContent() {
        return this.nodeValue;
    }

    set textContent(v) {
        this.nodeValue = String(v);
    }

    splitText(offset) {
        const tail = this.nodeValue.slice(offset);
        this.nodeValue = this.nodeValue.slice(0, offset);
        const next = new MiniText(this._doc, tail);
        if (this.parentNode) {
            this.parentNode.insertBefore(next, this.nextSibling);
        }
        return next;
    }

    cloneNode() {
        return new MiniText(this._doc, this.nodeValue);
    }
}

class MiniFragment extends MiniNode {
    constructor(doc) {
        super(11, '#document-fragment');
        this._doc = doc;
    }

    get textContent() {
        return this.childNodes.map((c) => c.textContent).join('');
    }

    querySelectorAll(sel) {
        return MiniElement.prototype.querySelectorAll.call(this, sel);
    }
}

function makeClassList(el) {
    const getSet = () => new Set((el._className || '').split(/\s+/).filter(Boolean));
    const sync = (set) => { el._className = Array.from(set).join(' '); };
    return {
        add(...names) {
            const s = getSet();
            names.forEach((n) => n && s.add(n));
            sync(s);
        },
        remove(...names) {
            const s = getSet();
            names.forEach((n) => s.delete(n));
            sync(s);
        },
        toggle(name, force) {
            const s = getSet();
            const want = force === undefined ? !s.has(name) : Boolean(force);
            if (want) s.add(name);
            else s.delete(name);
            sync(s);
            return want;
        },
        contains(name) {
            return getSet().has(name);
        },
    };
}

function matchesSimple(el, selector) {
    if (!el || el.nodeType !== 1) return false;
    let part = selector.trim();
    if (!part) return false;

    // Support direct child :scope > ...
    if (part.startsWith(':scope > ')) {
        part = part.slice(':scope > '.length).trim();
    }

    // Handle descendant combinator (space)
    if (/\s+/.test(part)) {
        const tokens = part.split(/\s+/);
        const tail = tokens.pop();
        if (!matchesSimple(el, tail)) return false;
        let ancestor = el.parentElement;
        while (ancestor) {
            if (matchesSimple(ancestor, tokens.join(' '))) return true;
            ancestor = ancestor.parentElement;
        }
        return false;
    }

    // Attribute selector [data-foo="bar"] or [data-foo]
    const attrMatches = [...part.matchAll(/\[([a-zA-Z0-9_-]+)(?:="([^"]*)")?\]/g)];
    const withoutAttrs = part.replace(/\[[^\]]+\]/g, '');

    const classes = [...withoutAttrs.matchAll(/\.([a-zA-Z0-9_-]+)/g)].map((m) => m[1]);
    const idMatch = withoutAttrs.match(/#([a-zA-Z0-9_-]+)/);
    const tagMatch = withoutAttrs.match(/^([a-zA-Z][a-zA-Z0-9]*)/);

    if (tagMatch && el.tagName !== tagMatch[1].toUpperCase()) return false;
    if (idMatch && el.id !== idMatch[1]) return false;
    for (const cls of classes) {
        if (!el.classList.contains(cls)) return false;
    }
    for (const [, attr, expected] of attrMatches) {
        const actual = el.getAttribute(attr);
        if (actual === null) return false;
        if (expected !== undefined && actual !== expected) return false;
    }
    return true;
}

class MiniElement extends MiniNode {
    constructor(doc, tagName) {
        super(1, tagName.toUpperCase());
        this._doc = doc;
        this.tagName = tagName.toUpperCase();
        this._className = '';
        this.classList = makeClassList(this);
        this.attributes = new Map();
        this.style = {};
        this.hidden = false;
        this.disabled = false;
        this.value = '';
        this.listeners = new Map();
        this.dataset = new Proxy({}, {
            get: (_, prop) => {
                const attr = 'data-' + String(prop).replace(/[A-Z]/g, (m) => '-' + m.toLowerCase());
                return this.attributes.has(attr) ? this.attributes.get(attr) : undefined;
            },
            set: (_, prop, val) => {
                const attr = 'data-' + String(prop).replace(/[A-Z]/g, (m) => '-' + m.toLowerCase());
                this.attributes.set(attr, String(val));
                return true;
            },
        });
    }

    get id() {
        return this.attributes.get('id') || '';
    }

    set id(v) {
        this.attributes.set('id', String(v));
    }

    get className() {
        return this._className;
    }

    set className(v) {
        this._className = String(v || '');
    }

    get children() {
        return this.childNodes.filter((n) => n.nodeType === 1);
    }

    get textContent() {
        return this.childNodes.map((c) => c.textContent).join('');
    }

    set textContent(v) {
        this.childNodes.forEach((c) => { c.parentNode = null; });
        this.childNodes = [];
        if (v !== '' && v !== null && v !== undefined) {
            this.appendChild(new MiniText(this._doc, String(v)));
        }
    }

    set innerHTML(v) {
        if (v === '') {
            this.childNodes.forEach((c) => { c.parentNode = null; });
            this.childNodes = [];
            return;
        }
        throw new Error('Unexpected non-empty innerHTML write in annotations.js: ' + v);
    }

    setAttribute(k, v) {
        this.attributes.set(k, String(v));
    }

    getAttribute(k) {
        return this.attributes.has(k) ? this.attributes.get(k) : null;
    }

    addEventListener(type, fn) {
        if (!this.listeners.has(type)) this.listeners.set(type, []);
        this.listeners.get(type).push(fn);
    }

    dispatchEvent(evt) {
        evt.target ||= this;
        const handlers = this.listeners.get(evt.type) || [];
        for (const fn of handlers) {
            fn(evt);
        }
    }

    matches(selectorList) {
        return selectorList.split(',').some((sel) => matchesSimple(this, sel));
    }

    closest(selectorList) {
        let cur = this;
        while (cur && cur.nodeType === 1) {
            if (cur.matches(selectorList)) return cur;
            cur = cur.parentElement;
        }
        return null;
    }

    querySelectorAll(selectorList) {
        const results = [];
        const directOnly = selectorList.trim().startsWith(':scope > ');
        const visit = (node) => {
            for (const child of node.childNodes) {
                if (child.nodeType === 1) {
                    if (child.matches(selectorList)) results.push(child);
                    if (!directOnly) visit(child);
                }
            }
        };
        visit(this);
        return results;
    }

    querySelector(selectorList) {
        return this.querySelectorAll(selectorList)[0] || null;
    }

    cloneNode(deep = false) {
        const copy = new MiniElement(this._doc, this.tagName);
        copy._className = this._className;
        this.attributes.forEach((v, k) => copy.attributes.set(k, v));
        if (deep) {
            this.childNodes.forEach((child) => copy.appendChild(child.cloneNode(true)));
        }
        return copy;
    }

    getBoundingClientRect() {
        return { top: 200, bottom: 224, left: 120, right: 320, width: 200, height: 24 };
    }

    focus() {
        this._focused = true;
    }

    setSelectionRange() {}
    scrollIntoView() {}
}

function createMockEnv(lang = 'en') {
    const docListeners = [];
    const doc = {
        readyState: 'complete',
        documentElement: null,
        body: null,
        createElement(tag) { return new MiniElement(doc, tag); },
        createTextNode(text) { return new MiniText(doc, text); },
        createDocumentFragment() { return new MiniFragment(doc); },
        getElementById(id) { return doc.body.querySelector(`#${id}`); },
        querySelector(sel) { return doc.body.querySelector(sel); },
        querySelectorAll(sel) { return doc.body.querySelectorAll(sel); },
        addEventListener(type, fn, capture = false) {
            docListeners.push({ type, fn, capture: Boolean(capture) });
        },
        dispatchDocumentEvent(evt) {
            const ordered = [
                ...docListeners.filter((l) => l.type === evt.type && l.capture),
                ...docListeners.filter((l) => l.type === evt.type && !l.capture),
            ];
            let stoppedImmediate = false;
            evt.preventDefault ||= () => { evt.defaultPrevented = true; };
            evt.stopPropagation ||= () => {};
            evt.stopImmediatePropagation = () => { stoppedImmediate = true; };
            for (const listener of ordered) {
                if (stoppedImmediate) break;
                listener.fn(evt);
            }
        },
        createTreeWalker(rootNode, whatToShow) {
            const list = [];
            const walk = (n) => {
                for (const c of n.childNodes) {
                    if (whatToShow === 4 && c.nodeType === 3) list.push(c);
                    walk(c);
                }
            };
            walk(rootNode);
            let idx = -1;
            return {
                nextNode() {
                    idx += 1;
                    return list[idx] || null;
                },
            };
        },
    };
    doc.documentElement = new MiniElement(doc, 'html');
    doc.body = new MiniElement(doc, 'body');
    doc.documentElement.appendChild(doc.body);

    const chatWindow = doc.createElement('div');
    chatWindow.id = 'chat-window';
    const messagesContainer = doc.createElement('div');
    messagesContainer.id = 'chat-messages-container';
    chatWindow.appendChild(messagesContainer);

    const inputContainer = doc.createElement('div');
    inputContainer.id = 'message-input-container';
    const tray = doc.createElement('div');
    tray.id = 'annotation-composer-tray';
    tray.hidden = true;
    const form = doc.createElement('form');
    form.id = 'form-message';
    const textarea = doc.createElement('textarea');
    textarea.id = 'message-text';
    const sendBtn = doc.createElement('button');
    sendBtn.id = 'send-button';
    sendBtn.dataset.streaming = 'false';
    form.append(textarea, sendBtn);
    inputContainer.append(tray, form);

    doc.body.append(chatWindow, inputContainer);

    const resources = {
        en: { chat: loadLocaleDomain('en', 'chat'), chat_errors: loadLocaleDomain('en', 'chat_errors') },
        es: { chat: loadLocaleDomain('es', 'chat'), chat_errors: loadLocaleDomain('es', 'chat_errors') },
        ja: { chat: loadLocaleDomain('ja', 'chat'), chat_errors: loadLocaleDomain('ja', 'chat_errors') },
    };
    const i18n = createI18n({
        version: 1,
        language: lang,
        locales: { en: 'en-US', es: 'es-ES', ja: 'ja-JP' },
        resources,
    });

    const win = {
        document: doc,
        innerWidth: 1280,
        innerHeight: 800,
        AurvekI18n: i18n,
        currentConversationId: 42,
        admin_view: false,
        readonly_mode: false,
        isCurrentConversationLocked: false,
        currentChatView: 'chat',
        getSelection: () => ({ rangeCount: 0, isCollapsed: true, removeAllRanges() {} }),
        addEventListener() {},
    };

    const sandbox = {
        window: win,
        document: doc,
        Node: { ELEMENT_NODE: 1, TEXT_NODE: 3, DOCUMENT_FRAGMENT_NODE: 11 },
        NodeFilter: { SHOW_TEXT: 4 },
        setTimeout,
        clearTimeout,
        console,
        Date,
    };
    vm.createContext(sandbox);
    const code = fs.readFileSync(annotationsPath, 'utf8');
    vm.runInContext(code, sandbox);

    return { doc, win, api: win.AurvekAnnotations, messagesContainer, tray, textarea, sendBtn, form, inputContainer };
}

test('formatTextForCopyOrTts replaces valid markers, respects code spans, and localizes', () => {
    const { api } = createMockEnv('es');
    const refs = [
        { index: 1, selected_text: 'foo', comment: 'bar' },
        { index: 2, selected_text: 'baz', comment: 'qux' },
    ];
    const input = 'Ver [[annotation:1]], [[Annotation: 02]], inválido [[annotation:9]], código `[[annotation:1]]` y:\n```\n[[annotation:2]]\n```';
    const out = api.formatTextForCopyOrTts(input, refs);
    assert.equal(
        out,
        'Ver Anotación 1, Anotación 2, inválido [[annotation:9]], código `[[annotation:1]]` y:\n```\n[[annotation:2]]\n```'
    );
});

test('enhanceAssistantAnnotations creates localized chips only outside code/links/thinking and escapes XSS', () => {
    const { doc, api, messagesContainer } = createMockEnv('ja');
    const msg = doc.createElement('div');
    msg.className = 'message bot';
    const content = doc.createElement('div');
    content.className = 'message-content';
    const p = doc.createElement('p');
    p.append(
        doc.createTextNode('Check [[annotation:1]] and [[annotation:99]] and '),
        (() => { const c = doc.createElement('code'); c.textContent = '[[annotation:1]]'; return c; })(),
        doc.createTextNode(' and '),
        (() => { const a = doc.createElement('a'); a.textContent = '[[annotation:1]]'; return a; })()
    );
    const thinking = doc.createElement('details');
    thinking.className = 'thinking-block';
    thinking.textContent = '[[annotation:1]]';
    content.append(thinking, p);
    msg.appendChild(content);
    messagesContainer.appendChild(msg);

    const xssPayload = '<img src=x onerror=alert(1)>';
    api.enhanceAssistantAnnotations(content, [
        { index: 1, selected_text: xssPayload, comment: '<script>evil()</script>' },
    ]);

    const chips = content.querySelectorAll('.annotation-ref-chip');
    assert.equal(chips.length, 1);
    assert.equal(chips[0].textContent, '注釈 1');
    assert.equal(chips[0].dataset.annotationIndex, '1');
    assert.ok(p.textContent.includes('[[annotation:99]]'));
    assert.equal(content.querySelector('code').textContent, '[[annotation:1]]');
    assert.equal(content.querySelector('a').textContent, '[[annotation:1]]');
    assert.equal(thinking.textContent, '[[annotation:1]]');

    // Click chip opens single-item popover using safe textContent (no innerHTML XSS)
    chips[0].closest = (sel) => MiniElement.prototype.closest.call(chips[0], sel);
    messagesContainer.dispatchEvent({ type: 'click', target: chips[0], preventDefault() {}, stopPropagation() {} });
    const popover = doc.getElementById('annotation-list-popover');
    assert.equal(popover.hidden, false);
    assert.ok(popover.textContent.includes(xssPayload));
    assert.ok(popover.textContent.includes('<script>evil()</script>'));
    assert.equal(popover.querySelectorAll('img, script').length, 0);
});

test('renderMessageAnnotationsHeader renders sent pill once and toggles has-annotations-only', () => {
    const { doc, api, messagesContainer } = createMockEnv('en');

    // 1. Annotations-only user message
    const msgOnly = doc.createElement('div');
    msgOnly.className = 'message user';
    const contentOnly = doc.createElement('div');
    contentOnly.className = 'message-content';
    msgOnly.appendChild(contentOnly);
    messagesContainer.appendChild(msgOnly);

    api.renderMessageAnnotationsHeader(msgOnly, [
        { index: 1, selected_text: 'line A', comment: '' },
    ]);
    assert.equal(msgOnly.classList.contains('has-annotations-only'), true);
    assert.equal(contentOnly.querySelectorAll('.message-annotations-pill').length, 1);
    assert.equal(contentOnly.querySelector('.message-annotations-pill-label').textContent, '1 annotation');

    // 2. User message with accompanying text
    const msgWithText = doc.createElement('div');
    msgWithText.className = 'message user';
    const contentWithText = doc.createElement('div');
    contentWithText.className = 'message-content';
    const p = doc.createElement('p');
    p.textContent = 'Fix all of these';
    contentWithText.appendChild(p);
    msgWithText.appendChild(contentWithText);
    messagesContainer.appendChild(msgWithText);

    api.renderMessageAnnotationsHeader(msgWithText, [
        { index: 1, selected_text: 'A', comment: 'one' },
        { index: 2, selected_text: 'B', comment: 'two' },
    ]);
    assert.equal(msgWithText.classList.contains('has-annotations-only'), false);
    assert.equal(contentWithText.children[0].className, 'message-annotations-header');
    assert.equal(contentWithText.querySelector('.message-annotations-pill-label').textContent, '2 annotations');
});

test('getCleanElementText strips annotation pins and headers while preserving code newlines', () => {
    const { doc, api } = createMockEnv('en');
    const code = doc.createElement('code');
    const mark = doc.createElement('mark');
    mark.className = 'annotation-highlight';
    mark.textContent = 'const x = 1;';
    const pin = doc.createElement('button');
    pin.className = 'annotation-pin';
    pin.textContent = '1';
    code.append(mark, pin, doc.createTextNode('\nreturn x;'));

    assert.equal(api.getCleanElementText(code), 'const x = 1;\nreturn x;');
});

test('pending workflow: wrap, confirm, renumber on delete, Escape capture, take & restore snapshot', () => {
    const { doc, win, api, messagesContainer, tray, textarea } = createMockEnv('en');
    const msg = doc.createElement('div');
    msg.className = 'message bot';
    msg.dataset.messageId = '77';
    const content = doc.createElement('div');
    content.className = 'message-content';
    const p = doc.createElement('p');
    const textNode = doc.createTextNode('First phrase and second phrase.');
    p.appendChild(textNode);
    content.appendChild(p);
    msg.appendChild(content);
    messagesContainer.appendChild(msg);

    const makeRange = (node, start, end) => ({
        collapsed: false,
        startContainer: node,
        startOffset: start,
        endContainer: node,
        endOffset: end,
        commonAncestorContainer: node,
        intersectsNode: (n) => n === node,
        cloneRange() { return this; },
        cloneContents() {
            const f = doc.createDocumentFragment();
            f.appendChild(doc.createTextNode(node.nodeValue.slice(start, end)));
            return f;
        },
        getClientRects: () => [{ top: 100, bottom: 120, left: 50, right: 150, width: 100, height: 20 }],
        getBoundingClientRect: () => ({ top: 100, bottom: 120, left: 50, right: 150, width: 100, height: 20 }),
    });

    // Add annotation #1
    api._internal.state.activeSelection = {
        range: makeRange(textNode, 0, 12),
        selectedText: 'First phrase',
        messageEl: msg,
        messageContent: content,
        messageId: 77,
        threadId: null,
    };
    api._internal.handleAddToChatClick();
    assert.equal(api.getPendingCount(), 1);
    assert.equal(tray.hidden, false);

    // Fill comment in create popover & confirm
    const editor = doc.getElementById('annotation-editor-popover');
    assert.equal(editor.hidden, false);
    const editorInput = editor.querySelector('.annotation-editor-textarea');
    editorInput.value = 'Great opening';
    api._internal.closeEditorPopover({ commit: true, focusComposer: true });
    assert.equal(textarea._focused, true);
    assert.equal(api.getPending()[0].comment, 'Great opening');
    assert.equal(content.querySelector('.annotation-pin').textContent, '1');
    assert.equal(content.querySelector('mark.annotation-highlight').classList.contains('is-active'), false);

    // Add annotation #2 on the remaining text node
    const remainingText = p.childNodes[p.childNodes.length - 1];
    api._internal.state.activeSelection = {
        range: makeRange(remainingText, 5, 18),
        selectedText: 'second phrase',
        messageEl: msg,
        messageContent: content,
        messageId: 77,
        threadId: null,
    };
    api._internal.handleAddToChatClick();
    api._internal.closeEditorPopover({ commit: true });
    assert.equal(api.getPendingCount(), 2);
    assert.equal(tray.querySelector('.annotation-composer-pill-label').textContent, '2 annotations');

    // Escape closes editor popover and stops propagation before bubble handlers
    api._internal.openEditorPopover('edit', api.getPending()[0].id);
    let bubbleEscCalled = false;
    doc.addEventListener('keydown', () => { bubbleEscCalled = true; }, false);
    doc.dispatchDocumentEvent({ type: 'keydown', key: 'Escape' });
    assert.equal(bubbleEscCalled, false);
    assert.equal(doc.getElementById('annotation-editor-popover').hidden, true);

    // Delete #1 -> remaining #2 renumbers to pin "1" and DOM text stays intact
    api._internal.deletePendingAnnotation(api.getPending()[0].id);
    assert.equal(api.getPendingCount(), 1);
    assert.equal(content.querySelector('.annotation-pin').textContent, '1');
    assert.equal(api.getCleanElementText(p), 'First phrase and second phrase.');

    // Take snapshot for send -> clears DOM & tray; restore brings composer pill back
    const snapshot = api.takePendingForSend();
    assert.equal(snapshot.payload.length, 1);
    assert.equal(snapshot.payload[0].source_message_id, 77);
    assert.equal(api.hasPending(), false);
    assert.equal(content.querySelectorAll('.annotation-pin').length, 0);
    assert.equal(tray.hidden, true);

    api.restorePendingSnapshot(snapshot);
    assert.equal(api.getPendingCount(), 1);
    assert.equal(tray.hidden, false);

    // Guards: admin_view, readonly_mode, streaming, locked block canAnnotate()
    assert.equal(api.canAnnotate(), true);
    win.readonly_mode = true;
    assert.equal(api.canAnnotate(), false);
    win.readonly_mode = false;
    win.admin_view = true;
    assert.equal(api.canAnnotate(), false);
    win.admin_view = false;
    doc.getElementById('send-button').dataset.streaming = 'true';
    assert.equal(api.canAnnotate(), false);
});

test('Scratchpad single-thread rule auto-anchors first thread and blocks cross-thread annotations', () => {
    const { doc, win, api, messagesContainer } = createMockEnv('en');
    const anchored = [];
    win.AurvekScratchpad = {
        isActive: () => true,
        anchorThread: (tid) => anchored.push(tid),
    };

    const makeThreadMsg = (tid, text) => {
        const thread = doc.createElement('article');
        thread.className = 'scratchpad-thread';
        thread.dataset.threadId = String(tid);
        const msg = doc.createElement('div');
        msg.className = 'message bot';
        const content = doc.createElement('div');
        content.className = 'message-content';
        const p = doc.createElement('p');
        const tn = doc.createTextNode(text);
        p.appendChild(tn);
        content.appendChild(p);
        msg.appendChild(content);
        thread.appendChild(msg);
        messagesContainer.appendChild(thread);
        return { msg, content, tn };
    };

    const t1 = makeThreadMsg(101, 'Thread one text');
    const t2 = makeThreadMsg(202, 'Thread two text');
    const mkRange = (node, s, e) => ({
        collapsed: false,
        startContainer: node,
        startOffset: s,
        endContainer: node,
        endOffset: e,
        commonAncestorContainer: node,
        intersectsNode: (n) => n === node,
        cloneRange() { return this; },
        getClientRects: () => [{ top: 100, bottom: 120, left: 50, right: 150, width: 100, height: 20 }],
        getBoundingClientRect: () => ({ top: 100, bottom: 120, left: 50, right: 150, width: 100, height: 20 }),
    });

    api._internal.state.activeSelection = {
        range: mkRange(t1.tn, 0, 10),
        selectedText: 'Thread one',
        messageEl: t1.msg,
        messageContent: t1.content,
        messageId: 10,
        threadId: 101,
    };
    api._internal.handleAddToChatClick();
    api._internal.closeEditorPopover({ commit: true });

    assert.deepEqual(anchored, [101]);
    assert.equal(api.getPendingThreadId(), 101);

    // Attempt to annotate thread 202 while thread 101 has pending annotations
    api._internal.state.activeSelection = {
        range: mkRange(t2.tn, 0, 10),
        selectedText: 'Thread two',
        messageEl: t2.msg,
        messageContent: t2.content,
        messageId: 20,
        threadId: 202,
    };
    api._internal.handleAddToChatClick();

    assert.equal(api.getPendingCount(), 1);
    const toast = doc.getElementById('annotation-toast');
    assert.equal(toast.hidden, false);
    assert.match(toast.textContent, /Finish or clear pending annotations/i);
});

test('edit-mode direct send commits edited comment, IME/modal Escape are ignored, and live i18n refreshes editor', () => {
    const { doc, win, api, messagesContainer } = createMockEnv('en');
    const msg = doc.createElement('div');
    msg.className = 'message bot';
    msg.dataset.messageId = '88';
    const content = doc.createElement('div');
    content.className = 'message-content';
    const p = doc.createElement('p');
    const tn = doc.createTextNode('Alpha beta gamma');
    p.appendChild(tn);
    content.appendChild(p);
    msg.appendChild(content);
    messagesContainer.appendChild(msg);

    const mkRange = (node, s, e) => ({
        collapsed: false,
        startContainer: node,
        startOffset: s,
        endContainer: node,
        endOffset: e,
        commonAncestorContainer: node,
        intersectsNode: (n) => n === node,
        cloneRange() { return this; },
        getClientRects: () => [{ top: 100, bottom: 120, left: 50, right: 150, width: 100, height: 20 }],
        getBoundingClientRect: () => ({ top: 100, bottom: 120, left: 50, right: 150, width: 100, height: 20 }),
    });

    api._internal.state.activeSelection = {
        range: mkRange(tn, 0, 10),
        selectedText: 'Alpha beta',
        messageEl: msg,
        messageContent: content,
        messageId: 88,
        threadId: null,
    };
    api._internal.handleAddToChatClick();
    // Clicking outside in create mode keeps optional-comment annotation instead of deleting it
    api._internal.closeEditorPopover({ commit: false, outsideClick: true });
    assert.equal(api.getPendingCount(), 1);
    assert.equal(api.getPending()[0].comment, '');

    // Open in edit mode, modify text, verify IME Escape does NOT close editor
    api._internal.openEditorPopover('edit', api.getPending()[0].id);
    const editor = doc.getElementById('annotation-editor-popover');
    const ta = editor.querySelector('.annotation-editor-textarea');
    ta.value = 'Updated comment';
    doc.dispatchDocumentEvent({ type: 'keydown', key: 'Escape', isComposing: true });
    assert.equal(editor.hidden, false);

    // Live language change refreshes Save/Cancel labels without wiping textarea value
    win.AurvekI18n.setPayload({
        version: 1,
        language: 'es',
        locales: { en: 'en-US', es: 'es-ES', ja: 'ja-JP' },
        resources: {
            en: { chat: loadLocaleDomain('en', 'chat'), chat_errors: loadLocaleDomain('en', 'chat_errors') },
            es: { chat: loadLocaleDomain('es', 'chat'), chat_errors: loadLocaleDomain('es', 'chat_errors') },
            ja: { chat: loadLocaleDomain('ja', 'chat'), chat_errors: loadLocaleDomain('ja', 'chat_errors') },
        },
    });
    assert.equal(ta.value, 'Updated comment');
    assert.equal(editor.querySelector('.annotation-btn-primary').textContent, 'Guardar');

    // Open modal blocks capture-phase Escape from stealing modal close
    const modal = doc.createElement('div');
    modal.className = 'modal show';
    doc.body.appendChild(modal);
    doc.dispatchDocumentEvent({ type: 'keydown', key: 'Escape' });
    assert.equal(editor.hidden, false);
    modal.remove();

    // Direct send via takePendingForSend commits edited comment from edit mode!
    const snap = api.takePendingForSend(42);
    assert.equal(snap.payload[0].comment, 'Updated comment');
    assert.equal(content.querySelectorAll('.annotation-pin').length, 0);

    // Restore re-wraps DOM pin & highlight cleanly in the same conversation
    api.restorePendingSnapshot(snap);
    assert.equal(api.getPendingCount(), 1);
    assert.equal(content.querySelectorAll('.annotation-pin').length, 1);

    // Conversation mismatch rejects taking pending annotations into another chat
    const wrongConvSnap = api.takePendingForSend(999);
    assert.equal(wrongConvSnap, null);
    assert.equal(api.getPendingCount(), 0);
});

test('attachment upload echo without .message-content renders sent pill & budget=0 never bypasses cap', () => {
    const { doc, api, messagesContainer } = createMockEnv('en');
    // Mirrors fileHandling.js createAttachmentUploadEcho() (direct child inside .message.user)
    const uploadMsg = doc.createElement('div');
    uploadMsg.className = 'message user';
    const pdfCard = doc.createElement('div');
    pdfCard.className = 'chat-pdf-attachment';
    pdfCard.textContent = 'spec.pdf';
    uploadMsg.appendChild(pdfCard);
    messagesContainer.appendChild(uploadMsg);

    const header = api.renderMessageAnnotationsHeader(uploadMsg, [
        { index: 1, selected_text: 'quoted', comment: 'check page 2' },
    ]);
    assert.ok(header);
    assert.ok(uploadMsg.querySelector('.message-content'));
    assert.equal(uploadMsg.classList.contains('has-annotations-only'), false);
    assert.equal(uploadMsg.querySelector('.message-annotations-pill-label').textContent, '1 annotation');

    // cleanText with maxLen === 0 must clamp to empty string, never unlimited
    assert.equal(api._internal.cleanText('overflow', 0), '');

    // Unannotated bot message copy must NOT rewrite literal [[annotation:1]]
    assert.equal(api.formatTextForCopyOrTts('Literal [[annotation:1]] text', null), 'Literal [[annotation:1]] text');
    assert.equal(api.formatTextForCopyOrTts('Literal [[annotation:1]] text', []), 'Literal [[annotation:1]] text');

    // User annotations-only message formatting for copy/TTS
    const userCopy = api.formatUserAnnotationsForCopyOrTts('', [
        { index: 1, selected_text: 'foo', comment: 'fix foo' },
    ]);
    assert.match(userCopy, /Annotation 1/);
    assert.match(userCopy, /foo/);
    assert.match(userCopy, /fix foo/);
});

test('Multi-AI streaming rebind targets only detached owning slide & preserves sibling chips', () => {
    const { doc, api, messagesContainer } = createMockEnv('en');
    const msg = doc.createElement('div');
    msg.className = 'message bot multi-ai-message';

    const makeSlide = (llmId, active, text) => {
        const slide = doc.createElement('div');
        slide.className = active ? 'multi-ai-slide active' : 'multi-ai-slide';
        slide.dataset.llmId = String(llmId);
        const content = doc.createElement('div');
        content.className = 'multi-ai-slide-content';
        const p = doc.createElement('p');
        p.appendChild(doc.createTextNode(text));
        content.appendChild(p);
        slide.appendChild(content);
        return { slide, content, p };
    };

    const s1 = makeSlide(10, true, 'First [[annotation:1]] and second [[annotation:1]]');
    const s2 = makeSlide(20, false, 'Hidden [[annotation:1]]');
    msg.append(s1.slide, s2.slide);
    messagesContainer.appendChild(msg);

    const refs = [{ index: 1, selected_text: 'quote', comment: 'note' }];
    api.enhanceAssistantAnnotations(s1.p, refs);
    const s1Chips = s1.p.querySelectorAll('.annotation-ref-chip');
    assert.equal(s1Chips.length, 2);

    // Click the SECOND chip on slide 10
    messagesContainer.dispatchEvent({ type: 'click', target: s1Chips[1], preventDefault() {}, stopPropagation() {} });
    assert.equal(api._internal.state.activePopover.triggerEl, s1Chips[1]);
    assert.equal(api._internal.state.activePopover.slideLlmId, '10');
    assert.equal(api._internal.state.activePopover.chipOrdinal, 1);

    // Streaming chunk arrives on hidden slide 20 -> must NOT steal activePopover from live slide 10!
    api.enhanceAssistantAnnotations(s2.p, refs);
    assert.equal(api._internal.state.activePopover.triggerEl, s1Chips[1]);
    assert.equal(api._internal.state.activePopover.slideLlmId, '10');

    // Re-rendering slide 10 detaches old chips -> must rebind to the SECOND chip (ordinal 1) on slide 10
    s1.p.textContent = 'First [[annotation:1]] and second [[annotation:1]] extended';
    api.enhanceAssistantAnnotations(s1.p, refs);
    const newS1Chips = s1.p.querySelectorAll('.annotation-ref-chip');
    assert.equal(api._internal.state.activePopover.triggerEl, newS1Chips[1]);
});

test('Scratchpad 0-pending re-anchors cleanly, rewrap skips structural list whitespace & restores sibling bubble', () => {
    const { doc, win, api, messagesContainer } = createMockEnv('en');
    const anchored = [];
    let currentThreadId = 101;
    win.AurvekScratchpad = {
        isActive: () => true,
        getActiveThreadId: () => currentThreadId,
        anchorThread: (tid) => { currentThreadId = tid; anchored.push(tid); },
    };

    const thread202 = doc.createElement('article');
    thread202.className = 'scratchpad-thread';
    thread202.dataset.threadId = '202';
    const msg = doc.createElement('div');
    msg.className = 'message bot';
    msg.dataset.messageId = '500';
    const content = doc.createElement('div');
    content.className = 'message-content';
    const ul = doc.createElement('ul');
    const wsNode = doc.createTextNode('\n');
    const li1 = doc.createElement('li');
    li1.appendChild(doc.createTextNode('Repeat item'));
    const wsNode2 = doc.createTextNode('\n');
    const li2 = doc.createElement('li');
    const li2Text = doc.createTextNode('Repeat item');
    li2.appendChild(li2Text);
    ul.append(wsNode, li1, wsNode2, li2);
    content.appendChild(ul);
    msg.appendChild(content);
    thread202.appendChild(msg);
    messagesContainer.appendChild(thread202);

    // 0 pending annotations while thread 101 is anchored -> annotating thread 202 re-anchors to 202
    const r = {
        collapsed: false,
        startContainer: li2Text,
        startOffset: 0,
        endContainer: li2Text,
        endOffset: 11,
        commonAncestorContainer: li2Text,
        intersectsNode: (n) => n === li2Text,
        cloneRange() { return this; },
        getClientRects: () => [{ top: 100, bottom: 120, left: 50, right: 150, width: 100, height: 20 }],
        getBoundingClientRect: () => ({ top: 100, bottom: 120, left: 50, right: 150, width: 100, height: 20 }),
    };
    api._internal.state.activeSelection = {
        range: r,
        selectedText: 'Repeat item',
        messageEl: msg,
        messageContent: content,
        messageId: 500,
        threadId: 202,
    };
    api._internal.handleAddToChatClick();
    api._internal.closeEditorPopover({ commit: true });
    assert.deepEqual(anchored, [202]);
    assert.equal(api.getPendingCount(), 1);
    assert.equal(api.getPending()[0].occurrence_index, 1);

    // Prepend an attachment-only sibling bubble sharing data-message-id="500"
    const attachBubble = doc.createElement('div');
    attachBubble.className = 'message user';
    attachBubble.dataset.messageId = '500';
    const attachContent = doc.createElement('div');
    attachContent.className = 'message-content';
    attachBubble.appendChild(attachContent);
    thread202.insertBefore(attachBubble, msg);

    // Take & restore snapshot -> must restore onto 2nd li of msg (skipping attachBubble and ul whitespace)
    const snap = api.takePendingForSend(42);
    api.restorePendingSnapshot(snap);
    assert.equal(ul.querySelectorAll(':scope > mark').length, 0);
    assert.equal(li1.querySelectorAll('mark').length, 0);
    assert.equal(li2.querySelectorAll('mark').length, 1);
    assert.equal(li2.querySelectorAll('.annotation-pin').length, 1);

    // Locked conversation blocks opening editor popover on pin click
    win.isCurrentConversationLocked = true;
    api._internal.openEditorPopover('edit', api.getPending()[0].id);
    assert.equal(doc.getElementById('annotation-editor-popover').hidden, true);
});

test('clicking send button with over-budget comment blocks send once without truncating', () => {
    const { doc, api, messagesContainer } = createMockEnv('en');

    const msg = doc.createElement('div');
    msg.className = 'message bot';
    msg.dataset.messageId = '601';
    const content = doc.createElement('div');
    content.className = 'message-content';
    const p = doc.createElement('p');
    const textNode = doc.createTextNode('Selected phrase here for budget check.');
    p.appendChild(textNode);
    content.appendChild(p);
    msg.appendChild(content);
    messagesContainer.appendChild(msg);

    const range = {
        collapsed: false,
        startContainer: textNode,
        startOffset: 0,
        endContainer: textNode,
        endOffset: 15,
        commonAncestorContainer: textNode,
        intersectsNode: (n) => n === textNode,
        cloneRange() { return this; },
        getClientRects: () => [{ top: 100, bottom: 120, left: 50, right: 150, width: 100, height: 20 }],
        getBoundingClientRect: () => ({ top: 100, bottom: 120, left: 50, right: 150, width: 100, height: 20 }),
    };

    api._internal.state.activeSelection = {
        range,
        selectedText: 'Selected phrase',
        messageEl: msg,
        messageContent: content,
        messageId: 601,
        threadId: null,
    };
    api._internal.handleAddToChatClick();
    const editor = doc.getElementById('annotation-editor-popover');
    const ta = editor.querySelector('.annotation-editor-textarea');
    ta.value = 'x'.repeat(4005);

    // Pointerdown on #send-button must leave the editor open without triggering a premature toast
    const sendBtn = doc.getElementById('send-button');
    doc.dispatchDocumentEvent({ type: 'pointerdown', target: sendBtn });
    assert.equal(editor.hidden, false);
    const toast = doc.getElementById('annotation-toast');
    assert.equal(toast ? toast.hidden : true, true);

    // Direct send validation blocks and shows toast without truncating draft text
    assert.equal(api.validateBeforeSend(), false);
    assert.equal(doc.getElementById('annotation-toast').hidden, false);
    assert.equal(editor.hidden, false);
    assert.equal(ta.value.length, 4005);
    assert.equal(api.takePendingForSend(42), null);
    assert.equal(editor.hidden, false);

    // Trimming comment below cap succeeds cleanly
    ta.value = 'Fits nicely';
    assert.equal(api.validateBeforeSend(), true);
    const snap = api.takePendingForSend(42);
    assert.equal(snap.payload[0].comment, 'Fits nicely');
    assert.equal(editor.hidden, true);
    if (api._internal.state.toastTimer) clearTimeout(api._internal.state.toastTimer);
});
