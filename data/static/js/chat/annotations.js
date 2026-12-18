/* annotations.js — Inline text annotations UI for Aurvek webchat.
 *
 * Allows selecting text inside completed chat messages, attaching numbered
 * inline pins + optional comments via a single "Add to chat" action, reviewing
 * or editing pending annotations in the composer pill popover, displaying sent
 * user annotation pills, and turning assistant [[annotation:N]] citations into
 * interactive localized chips with hover/click inspection popovers.
 */
(function (root) {
    'use strict';

    const MAX_ANNOTATIONS = 30;
    const MAX_SELECTED_TEXT_CHARS = 4000;
    const MAX_COMMENT_CHARS = 4000;
    const MAX_TOTAL_CHARS = 60000;
    const HOVER_CLOSE_DELAY_MS = 180;
    const SELECTION_DEBOUNCE_MS = 180;
    const TOAST_DURATION_MS = 3200;

    // Matches backend chat/services/annotations.py _CANONICAL_MARKER_RE (ASCII whitespace only)
    const ANNOTATION_MARKER_RE = /\[\[[ \t\r\n\f\v]*annotation[ \t\r\n\f\v]*:[ \t\r\n\f\v]*0*([1-9]\d{0,5})[ \t\r\n\f\v]*\]\]/gi;
    const FENCE_OR_INLINE_CODE_RE = /(```[\s\S]*?```|~~~[\s\S]*?~~~|`[^`\n]+`)/g;
    const POSITIVE_INT_RE = /^[1-9]\d{0,18}$/;

    const EXCLUDED_SELECTION_SELECTOR = [
        '.annotation-pin',
        '.annotation-ref-chip',
        '.message-annotations-header',
        '.message-info',
        '.icon-container',
        '.thinking-block',
        '.sources-block',
        '.code-header',
        '.multi-ai-header',
        '.multi-ai-slide-header',
        '.multi-ai-slide:not(.active)',
        '.message-phone-provenance',
        '.message-channel-provenance',
        '.message-interruption-state',
        '.scratchpad-thread-header',
        '.user-msg-toggle',
        '.code-block-toggle',
        '.chat-pdf-attachment',
        '.chat-text-attachment',
        'button',
        'input',
        'textarea',
        'select',
        'summary',
    ].join(', ');

    const EXCLUDED_CHIP_WALK_SELECTOR = [
        'pre',
        'code',
        '.code-block',
        '.thinking-block',
        '.sources-block',
        'a',
        'button',
        '.annotation-ref-chip',
        '.annotation-pin',
        'script',
        'style',
        'textarea',
        'input',
    ].join(', ');

    const BLOCK_BOUNDARY_SELECTOR = 'p, div, li, tr, td, th, pre, blockquote, h1, h2, h3, h4, h5, h6';

    const STRUCTURAL_PARENT_TAGS = new Set([
        'TABLE', 'THEAD', 'TBODY', 'TFOOT', 'TR', 'COLGROUP', 'UL', 'OL', 'DL',
    ]);

    const state = {
        initialized: false,
        pending: [],
        pendingConversationId: null,
        pendingThreadId: null,
        nextId: 1,
        activeSelection: null,
        activeEditor: null,      // { mode: 'create'|'edit', annotationId, anchorEl }
        activePopover: null,     // { kind: 'composer'|'message'|'ref', triggerEl, messageEl, slideLlmId, annotationIndex, chipOrdinal, pinned, items }
        hoverCloseTimer: null,
        selectionTimer: null,
        toastTimer: null,
        ignoreScrollUntil: 0,
        isPointerDown: false,
        composerObserver: null,
        sidebarObserver: null,
        portals: {
            selectionBar: null,
            editorPopover: null,
            listPopover: null,
            toast: null,
        },
    };

    function t(key, params) {
        if (root.AurvekI18n && typeof root.AurvekI18n.t === 'function') {
            return root.AurvekI18n.t(key, params);
        }
        if (key === 'chat.annotations_count') {
            const count = params?.count ?? 0;
            return count === 1 ? '1 annotation' : `${count} annotations`;
        }
        if (key === 'chat.annotations_item_label') {
            return `Annotation ${params?.index ?? ''}`.trim();
        }
        return key;
    }

    function codePointLength(str) {
        if (typeof str !== 'string' || !str) return 0;
        return Array.from(str).length;
    }

    function sliceCodePoints(str, maxLen) {
        if (typeof str !== 'string') return '';
        if (maxLen <= 0) return '';
        const cps = Array.from(str);
        return cps.length <= maxLen ? str : cps.slice(0, maxLen).join('');
    }

    function cleanText(value, maxLen) {
        if (typeof value !== 'string') return '';
        const cleaned = value.replace(/\x00/g, '').replace(/\r\n?/g, '\n').trim();
        if (typeof maxLen === 'number') {
            return sliceCodePoints(cleaned, Math.max(0, maxLen));
        }
        return cleaned;
    }

    function parsePositiveMessageId(raw) {
        if (raw === null || raw === undefined) return null;
        const str = String(raw).trim();
        if (!POSITIVE_INT_RE.test(str)) return null;
        const num = Number(str);
        return Number.isSafeInteger(num) ? num : str;
    }

    /* Read globals declared either on window/root or as top-level let/var in chat.js */
    function getActiveConversationId() {
        if (typeof currentConversationId !== 'undefined') return currentConversationId;
        return root.currentConversationId ?? null;
    }

    function isConversationLockedState() {
        if (typeof isCurrentConversationLocked !== 'undefined' && isCurrentConversationLocked) return true;
        return Boolean(root.isCurrentConversationLocked);
    }

    function isBookmarksViewState() {
        if (typeof root.isMyBookmarksView === 'function' && root.isMyBookmarksView()) return true;
        if (typeof isMyBookmarksView === 'function' && isMyBookmarksView()) return true;
        if (typeof currentChatView !== 'undefined' && currentChatView === 'bookmarks') return true;
        return root.currentChatView === 'bookmarks';
    }

    function isConversationLoadingState() {
        if (typeof isLoading !== 'undefined' && isLoading) return true;
        return Boolean(root.isLoading);
    }

    function normalizeAnnotationsList(list) {
        if (!Array.isArray(list)) return [];
        const out = [];
        for (let i = 0; i < list.length; i += 1) {
            const item = list[i];
            if (!item || typeof item !== 'object') continue;
            const selectedText = cleanText(String(item.selected_text || ''), MAX_SELECTED_TEXT_CHARS);
            if (!selectedText) continue;
            const comment = cleanText(String(item.comment || ''), MAX_COMMENT_CHARS);
            const rawIdx = Number.parseInt(item.index, 10);
            const idx = Number.isInteger(rawIdx) && rawIdx > 0 ? rawIdx : out.length + 1;
            const entry = {
                index: idx,
                selected_text: selectedText,
                comment,
            };
            const sourceId = parsePositiveMessageId(item.source_message_id);
            if (sourceId !== null) {
                entry.source_message_id = sourceId;
            }
            out.push(entry);
        }
        return out;
    }

    function totalPendingChars(excludeId = null) {
        let total = 0;
        for (const item of state.pending) {
            if (excludeId && item.id === excludeId) continue;
            total += codePointLength(item.selected_text) + codePointLength(item.comment);
        }
        return total;
    }

    function isComposerVisibleAndEnabled() {
        if ((typeof admin_view !== 'undefined' && admin_view) || root.admin_view) return false;
        if ((typeof readonly_mode !== 'undefined' && readonly_mode) || root.readonly_mode) return false;
        if (isConversationLockedState()) return false;
        if (isBookmarksViewState()) return false;
        const convId = getActiveConversationId();
        if (convId === null || convId === undefined) return false;
        if (document.documentElement?.dataset?.embedPresentation === 'entry') return false;

        const inputContainer = document.getElementById('message-input-container');
        if (!inputContainer) return false;
        if (inputContainer.style.display === 'none' || inputContainer.dataset.disabled === 'true') return false;

        const formEl = document.getElementById('form-message');
        if (!formEl || formEl.classList.contains('hidden') || formEl.style.display === 'none') return false;

        const audioControls = document.getElementById('audio-recording-controls');
        if (audioControls && !audioControls.classList.contains('hidden')) return false;

        const msgText = document.getElementById('message-text');
        if (msgText && (msgText.disabled || msgText.classList.contains('hidden'))) return false;

        return true;
    }

    function isStreamingActive() {
        const sendBtn = document.getElementById('send-button');
        return Boolean(sendBtn && sendBtn.dataset.streaming === 'true');
    }

    function isSubmitDisabled() {
        const submitBtn = document.querySelector('#form-message button[type="submit"]');
        return Boolean(submitBtn && submitBtn.disabled);
    }

    function canAnnotate() {
        return (
            isComposerVisibleAndEnabled() &&
            !isStreamingActive() &&
            !isConversationLoadingState() &&
            !isSubmitDisabled()
        );
    }

    function focusComposerWithoutScroll() {
        const input = document.getElementById('message-text');
        if (!input || input.disabled) return;
        try {
            input.focus({ preventScroll: true });
        } catch (err) {
            input.focus();
        }
    }

    function isCoarsePointer() {
        try {
            return Boolean(root.matchMedia && root.matchMedia('(pointer: coarse)').matches);
        } catch (err) {
            return false;
        }
    }

    /* ======================================================================
       DOM Portal Creation & Viewport-Clamped Positioning
       ====================================================================== */

    function ensurePortals() {
        if (!document.body) return;

        if (!state.portals.selectionBar) {
            const bar = document.createElement('div');
            bar.id = 'annotation-selection-bar';
            bar.className = 'annotation-portal annotation-selection-bar';
            bar.hidden = true;
            bar.setAttribute('role', 'toolbar');

            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'annotation-selection-btn';
            const icon = document.createElement('i');
            icon.className = 'far fa-comment-dots';
            icon.setAttribute('aria-hidden', 'true');
            const label = document.createElement('span');
            label.className = 'annotation-selection-btn-label';
            label.textContent = t('chat.annotations_add_to_chat');
            btn.append(icon, label);

            // Prevent browser / mobile touch from collapsing selection before click fires
            const preserveSelection = (e) => {
                e.preventDefault();
            };
            btn.addEventListener('pointerdown', preserveSelection);
            btn.addEventListener('mousedown', preserveSelection);
            btn.addEventListener('click', (e) => {
                e.preventDefault();
                e.stopPropagation();
                handleAddToChatClick();
            });

            bar.appendChild(btn);
            document.body.appendChild(bar);
            state.portals.selectionBar = bar;
        }

        if (!state.portals.editorPopover) {
            const pop = document.createElement('div');
            pop.id = 'annotation-editor-popover';
            pop.className = 'annotation-portal annotation-editor-popover';
            pop.hidden = true;
            pop.setAttribute('role', 'dialog');
            pop.setAttribute('aria-modal', 'false');
            document.body.appendChild(pop);
            state.portals.editorPopover = pop;
        }

        if (!state.portals.listPopover) {
            const pop = document.createElement('div');
            pop.id = 'annotation-list-popover';
            pop.className = 'annotation-portal annotation-popover-card';
            pop.hidden = true;
            pop.setAttribute('role', 'dialog');
            pop.addEventListener('mouseenter', () => {
                cancelHoverClose();
            });
            pop.addEventListener('mouseleave', () => {
                if (state.activePopover && !state.activePopover.pinned) {
                    scheduleHoverClose();
                }
            });
            document.body.appendChild(pop);
            state.portals.listPopover = pop;
        }

        if (!state.portals.toast) {
            const toast = document.createElement('div');
            toast.id = 'annotation-toast';
            toast.className = 'annotation-toast';
            toast.hidden = true;
            toast.setAttribute('role', 'status');
            toast.setAttribute('aria-live', 'polite');
            document.body.appendChild(toast);
            state.portals.toast = toast;
        }
    }

    function showToast(message) {
        ensurePortals();
        const toast = state.portals.toast;
        if (!toast || !message) return;
        toast.textContent = message;
        toast.hidden = false;
        if (state.toastTimer) clearTimeout(state.toastTimer);
        state.toastTimer = setTimeout(() => {
            toast.hidden = true;
            state.toastTimer = null;
        }, TOAST_DURATION_MS);
    }

    function notifyScratchpadThreadBlocked() {
        showToast(t('chat.annotations_scratchpad_single_thread'));
    }

    function positionPortal(portalEl, anchorRect, options = {}) {
        if (!portalEl || !anchorRect) return;
        const margin = options.margin ?? 8;
        const gap = options.gap ?? 8;
        const preferred = options.placement || 'top'; // 'top' | 'bottom'
        const align = options.align || 'center';      // 'center' | 'start' | 'end'

        portalEl.style.visibility = 'hidden';
        portalEl.hidden = false;

        const rect = portalEl.getBoundingClientRect();
        const vw = root.innerWidth || document.documentElement.clientWidth || 1024;
        const vh = root.innerHeight || document.documentElement.clientHeight || 768;

        let top;
        const topCandidate = anchorRect.top - rect.height - gap;
        const bottomCandidate = anchorRect.bottom + gap;

        if (preferred === 'top') {
            if (topCandidate >= margin) {
                top = topCandidate;
            } else if (bottomCandidate + rect.height <= vh - margin) {
                top = bottomCandidate;
            } else {
                top = Math.max(margin, Math.min(topCandidate, vh - rect.height - margin));
            }
        } else {
            if (bottomCandidate + rect.height <= vh - margin) {
                top = bottomCandidate;
            } else if (topCandidate >= margin) {
                top = topCandidate;
            } else {
                top = Math.max(margin, Math.min(bottomCandidate, vh - rect.height - margin));
            }
        }

        let left;
        if (align === 'start') {
            left = anchorRect.left;
        } else if (align === 'end') {
            left = anchorRect.right - rect.width;
        } else {
            left = anchorRect.left + (anchorRect.width - rect.width) / 2;
        }
        left = Math.max(margin, Math.min(left, vw - rect.width - margin));

        portalEl.style.top = `${Math.round(top)}px`;
        portalEl.style.left = `${Math.round(left)}px`;
        portalEl.style.visibility = '';
    }

    function cancelHoverClose() {
        if (state.hoverCloseTimer) {
            clearTimeout(state.hoverCloseTimer);
            state.hoverCloseTimer = null;
        }
    }

    function scheduleHoverClose() {
        cancelHoverClose();
        state.hoverCloseTimer = setTimeout(() => {
            state.hoverCloseTimer = null;
            if (state.activePopover && !state.activePopover.pinned) {
                closeListPopover();
            }
        }, HOVER_CLOSE_DELAY_MS);
    }

    function isRectVisibleInChatWindow(rect) {
        if (!rect || (rect.width === 0 && rect.height === 0)) return false;
        const chatWindow = document.getElementById('chat-window');
        if (!chatWindow) return true;
        const winRect = chatWindow.getBoundingClientRect();
        if (winRect.width === 0 && winRect.height === 0) return true;
        return rect.bottom > winRect.top && rect.top < winRect.bottom;
    }

    /* ======================================================================
       Selection Validation & Eligible Text Node Extraction (Single Source)
       ====================================================================== */

    function getElementNode(node) {
        if (!node) return null;
        return node.nodeType === Node.ELEMENT_NODE ? node : node.parentElement;
    }

    function isNodeInsideExcluded(node, stopAt) {
        let el = getElementNode(node);
        while (el && el !== stopAt) {
            if (typeof el.matches === 'function' && el.matches(EXCLUDED_SELECTION_SELECTOR)) {
                return true;
            }
            el = el.parentElement;
        }
        return false;
    }

    function collectEligibleRangeSlices(range, boundaryEl) {
        const slices = [];
        if (!range || range.collapsed || !boundaryEl) return slices;
        const common = range.commonAncestorContainer;
        const walkRoot = common.nodeType === Node.TEXT_NODE ? common.parentNode : common;
        if (!walkRoot) return slices;

        const walker = document.createTreeWalker(walkRoot, NodeFilter.SHOW_TEXT, null);
        let current = walker.nextNode();
        while (current) {
            let intersects = false;
            try {
                intersects = range.intersectsNode(current);
            } catch (err) {
                intersects = false;
            }
            if (intersects && current.nodeValue && !isNodeInsideExcluded(current, boundaryEl)) {
                const len = current.nodeValue.length;
                const start = current === range.startContainer ? range.startOffset : 0;
                const end = current === range.endContainer ? range.endOffset : len;
                if (start < end) {
                    const slice = current.nodeValue.slice(start, end);
                    const parentTag = current.parentElement?.tagName;
                    if (slice.trim() || !parentTag || !STRUCTURAL_PARENT_TAGS.has(parentTag)) {
                        slices.push({ node: current, start, end, slice });
                    }
                }
            }
            current = walker.nextNode();
        }
        return slices;
    }

    function hasBrBetween(prevNode, nextNode, boundaryEl) {
        if (!prevNode || !nextNode || prevNode === nextNode) return false;
        // Walk forward from prevNode up to nextNode within the same block
        let cur = prevNode;
        let steps = 0;
        while (cur && cur !== nextNode && cur !== boundaryEl && steps < 64) {
            steps += 1;
            if (cur.firstChild && cur !== prevNode) {
                cur = cur.firstChild;
            } else {
                while (cur && !cur.nextSibling && cur !== boundaryEl) {
                    cur = cur.parentNode;
                }
                if (!cur || cur === boundaryEl) break;
                cur = cur.nextSibling;
            }
            if (cur === nextNode) break;
            if (cur.nodeType === Node.ELEMENT_NODE && cur.tagName === 'BR') return true;
        }
        return false;
    }

    function extractTextFromSlices(slices, boundaryEl) {
        if (!slices || slices.length === 0) return '';
        let result = '';
        let prevNode = null;
        let prevBlock = null;

        for (const item of slices) {
            const curEl = getElementNode(item.node);
            const curBlock = curEl && typeof curEl.closest === 'function'
                ? curEl.closest(BLOCK_BOUNDARY_SELECTOR)
                : null;

            if (prevNode && result.length > 0) {
                const prevEndsSpace = /\s$/.test(result);
                const curStartsSpace = /^\s/.test(item.slice);
                if (prevBlock && curBlock && prevBlock !== curBlock) {
                    const isTableCellsSameRow = (
                        (prevBlock.tagName === 'TD' || prevBlock.tagName === 'TH') &&
                        (curBlock.tagName === 'TD' || curBlock.tagName === 'TH') &&
                        prevBlock.parentElement === curBlock.parentElement
                    );
                    if (isTableCellsSameRow) {
                        if (!prevEndsSpace && !curStartsSpace) result += '\t';
                    } else if (!result.endsWith('\n') && !item.slice.startsWith('\n')) {
                        result += '\n';
                    }
                } else if (hasBrBetween(prevNode, item.node, boundaryEl)) {
                    if (!result.endsWith('\n') && !item.slice.startsWith('\n')) {
                        result += '\n';
                    }
                }
            }
            result += item.slice;
            prevNode = item.node;
            prevBlock = curBlock;
        }
        return cleanText(result);
    }

    function extractCleanRangeText(range, boundaryEl = null) {
        if (!range || range.collapsed) return '';
        const boundary = boundaryEl || getElementNode(range.commonAncestorContainer)?.closest?.('.message-content');
        if (boundary) {
            const slices = collectEligibleRangeSlices(range, boundary);
            if (slices.length > 0) {
                return extractTextFromSlices(slices, boundary);
            }
            return '';
        }
        const fragment = range.cloneContents();
        fragment.querySelectorAll(EXCLUDED_SELECTION_SELECTOR).forEach((el) => el.remove());
        return cleanText(fragment.textContent || '');
    }

    function inspectSelectionRange(range) {
        if (!range || range.collapsed) return null;
        const container = document.getElementById('chat-messages-container');
        if (!container) return null;

        const startEl = getElementNode(range.startContainer);
        const endEl = getElementNode(range.endContainer);
        if (!startEl || !endEl) return null;

        const startContent = startEl.closest('.message-content');
        const endContent = endEl.closest('.message-content');
        if (!startContent || startContent !== endContent) return null;
        if (!container.contains(startContent)) return null;

        const messageEl = startContent.closest('.message');
        if (!messageEl || messageEl.classList.contains('temporary-message')) return null;

        if (isNodeInsideExcluded(range.startContainer, startContent)) return null;
        // Allow Chromium/Blink triple-click where endOffset === 0 sits at start of excluded sibling
        if (range.endOffset > 0 && isNodeInsideExcluded(range.endContainer, startContent)) return null;

        const slices = collectEligibleRangeSlices(range, startContent);
        if (slices.length === 0) return null;
        const selectedText = extractTextFromSlices(slices, startContent);
        if (!selectedText) return null;

        const threadEl = messageEl.closest('.scratchpad-thread[data-thread-id]');
        const rawThreadId = threadEl ? Number.parseInt(threadEl.dataset.threadId, 10) : null;
        const threadId = Number.isInteger(rawThreadId) && rawThreadId > 0 ? rawThreadId : null;

        return {
            range: range.cloneRange(),
            selectedText,
            messageEl,
            messageContent: startContent,
            messageId: parsePositiveMessageId(messageEl.dataset.messageId),
            threadId,
        };
    }

    function getRangeAnchorRect(range, preferLast = false) {
        if (!range) return null;
        const rects = range.getClientRects();
        if (rects && rects.length > 0) {
            if (preferLast) {
                for (let i = rects.length - 1; i >= 0; i -= 1) {
                    if (rects[i].width > 0 || rects[i].height > 0) {
                        return rects[i];
                    }
                }
            } else {
                for (let i = 0; i < rects.length; i += 1) {
                    if (rects[i].width > 0 || rects[i].height > 0) {
                        return rects[i];
                    }
                }
            }
        }
        const fallback = range.getBoundingClientRect();
        if (fallback && (fallback.width > 0 || fallback.height > 0)) {
            return fallback;
        }
        return null;
    }

    function hideSelectionBar() {
        if (state.selectionTimer) {
            clearTimeout(state.selectionTimer);
            state.selectionTimer = null;
        }
        state.activeSelection = null;
        if (state.portals.selectionBar) {
            state.portals.selectionBar.hidden = true;
        }
    }

    function evaluateCurrentSelection() {
        if (!canAnnotate()) {
            hideSelectionBar();
            return;
        }
        if (state.activeEditor) {
            hideSelectionBar();
            return;
        }
        const sel = root.getSelection ? root.getSelection() : null;
        if (!sel || sel.rangeCount === 0 || sel.isCollapsed) {
            hideSelectionBar();
            return;
        }
        const range = sel.getRangeAt(0);
        const info = inspectSelectionRange(range);
        if (!info) {
            hideSelectionBar();
            return;
        }
        const coarse = isCoarsePointer();
        const rect = getRangeAnchorRect(range, coarse);
        if (!rect) {
            hideSelectionBar();
            return;
        }

        ensurePortals();
        state.activeSelection = info;
        const label = state.portals.selectionBar.querySelector('.annotation-selection-btn-label');
        if (label) label.textContent = t('chat.annotations_add_to_chat');
        positionPortal(state.portals.selectionBar, rect, {
            placement: coarse ? 'bottom' : 'top',
            align: 'center',
            gap: coarse ? 12 : 8,
        });
    }

    /* ======================================================================
       DOM Highlighting, Numbered Pin Lifecycle & Failure Re-Wrap Recovery
       ====================================================================== */

    function insertPinAfterMark(lastMark, pin, boundaryEl) {
        if (!lastMark || !lastMark.parentNode) return;
        // Avoid nesting interactive <button> inside <a href>
        const linkAncestor = lastMark.parentElement?.closest?.('a');
        if (linkAncestor && boundaryEl && boundaryEl.contains(linkAncestor) && linkAncestor.parentNode) {
            linkAncestor.parentNode.insertBefore(pin, linkAncestor.nextSibling);
            return;
        }
        lastMark.parentNode.insertBefore(pin, lastMark.nextSibling);
    }

    function wrapRangeWithAnnotation(range, boundaryEl, annotationId, indexNumber, active = true) {
        const slices = collectEligibleRangeSlices(range, boundaryEl);
        const createdMarks = [];

        for (const item of slices) {
            let target = item.node;
            if (item.end < target.nodeValue.length) {
                target.splitText(item.end);
            }
            if (item.start > 0) {
                target = target.splitText(item.start);
            }
            if (!target.parentNode) continue;

            const mark = document.createElement('mark');
            mark.className = active ? 'annotation-highlight is-active' : 'annotation-highlight';
            mark.dataset.annotationId = annotationId;
            target.parentNode.insertBefore(mark, target);
            mark.appendChild(target);
            createdMarks.push(mark);
        }

        let pin = null;
        if (createdMarks.length > 0) {
            const lastMark = createdMarks[createdMarks.length - 1];
            pin = document.createElement('button');
            pin.type = 'button';
            pin.className = active ? 'annotation-pin is-active' : 'annotation-pin';
            pin.dataset.annotationId = annotationId;
            pin.textContent = String(indexNumber);
            pin.setAttribute('aria-label', t('chat.annotations_pin_aria', { index: indexNumber }));
            pin.title = t('chat.annotations_pin_aria', { index: indexNumber });
            insertPinAfterMark(lastMark, pin, boundaryEl);
        }

        return { marks: createdMarks, pin };
    }

    function buildEligibleMessageIndex(boundaryEl) {
        const walker = document.createTreeWalker(boundaryEl, NodeFilter.SHOW_TEXT, null);
        const segments = [];
        let combined = '';
        let prevNode = null;
        let prevBlock = null;
        let cur = walker.nextNode();
        while (cur) {
            if (cur.nodeValue && !isNodeInsideExcluded(cur, boundaryEl)) {
                const parentTag = cur.parentElement?.tagName;
                if (!cur.nodeValue.trim() && parentTag && STRUCTURAL_PARENT_TAGS.has(parentTag)) {
                    cur = walker.nextNode();
                    continue;
                }
                const curEl = getElementNode(cur);
                const curBlock = curEl && typeof curEl.closest === 'function'
                    ? curEl.closest(BLOCK_BOUNDARY_SELECTOR)
                    : null;
                if (prevNode && combined.length > 0) {
                    const prevEndsSpace = /\s$/.test(combined);
                    const curStartsSpace = /^\s/.test(cur.nodeValue);
                    if (prevBlock && curBlock && prevBlock !== curBlock) {
                        const isTableCellsSameRow = (
                            (prevBlock.tagName === 'TD' || prevBlock.tagName === 'TH') &&
                            (curBlock.tagName === 'TD' || curBlock.tagName === 'TH') &&
                            prevBlock.parentElement === curBlock.parentElement
                        );
                        if (isTableCellsSameRow) {
                            if (!prevEndsSpace && !curStartsSpace) combined += '\t';
                        } else if (!combined.endsWith('\n') && !cur.nodeValue.startsWith('\n')) {
                            combined += '\n';
                        }
                    } else if (hasBrBetween(prevNode, cur, boundaryEl)) {
                        if (!combined.endsWith('\n') && !cur.nodeValue.startsWith('\n')) {
                            combined += '\n';
                        }
                    }
                }
                const startPos = combined.length;
                combined += cur.nodeValue;
                segments.push({ node: cur, startPos, endPos: combined.length });
                prevNode = cur;
                prevBlock = curBlock;
            }
            cur = walker.nextNode();
        }
        return { combined, segments };
    }

    function computeOccurrenceIndex(boundaryEl, range, selectedText) {
        if (!boundaryEl || !range || !selectedText) return 0;
        const { combined, segments } = buildEligibleMessageIndex(boundaryEl);
        const targetSeg = segments.find((seg) => seg.node === range.startContainer);
        if (!targetSeg) return 0;
        const approxPos = targetSeg.startPos + (range.startOffset || 0);
        let count = 0;
        let idx = combined.indexOf(selectedText, 0);
        while (idx !== -1 && idx < approxPos) {
            count += 1;
            idx = combined.indexOf(selectedText, idx + 1);
        }
        return count;
    }

    function rewrapTextInMessage(messageEl, selectedText, annotationId, indexNumber, occurrenceIndex = 0) {
        if (!messageEl || !selectedText) return false;
        const boundaryEl = messageEl.querySelector('.message-content');
        if (!boundaryEl) return false;

        const { combined, segments } = buildEligibleMessageIndex(boundaryEl);
        let matchStart = -1;
        let searchFrom = 0;
        let seen = 0;
        const wanted = Number.isInteger(occurrenceIndex) && occurrenceIndex >= 0 ? occurrenceIndex : 0;
        while (true) {
            const found = combined.indexOf(selectedText, searchFrom);
            if (found === -1) break;
            matchStart = found;
            if (seen === wanted) break;
            seen += 1;
            searchFrom = found + 1;
        }
        if (matchStart === -1) return false;
        const matchEnd = matchStart + selectedText.length;

        const targetSlices = [];
        for (const seg of segments) {
            if (seg.endPos <= matchStart || seg.startPos >= matchEnd) continue;
            const localStart = Math.max(0, matchStart - seg.startPos);
            const localEnd = Math.min(seg.node.nodeValue.length, matchEnd - seg.startPos);
            if (localStart < localEnd) {
                const slice = seg.node.nodeValue.slice(localStart, localEnd);
                const parentTag = seg.node.parentElement?.tagName;
                if (slice.trim() || !parentTag || !STRUCTURAL_PARENT_TAGS.has(parentTag)) {
                    targetSlices.push({ node: seg.node, start: localStart, end: localEnd });
                }
            }
        }
        if (targetSlices.length === 0) return false;

        const createdMarks = [];
        for (const s of targetSlices) {
            let target = s.node;
            if (s.end < target.nodeValue.length) target.splitText(s.end);
            if (s.start > 0) target = target.splitText(s.start);
            if (!target.parentNode) continue;
            const mark = document.createElement('mark');
            mark.className = 'annotation-highlight';
            mark.dataset.annotationId = annotationId;
            target.parentNode.insertBefore(mark, target);
            mark.appendChild(target);
            createdMarks.push(mark);
        }
        if (createdMarks.length === 0) return false;

        const pin = document.createElement('button');
        pin.type = 'button';
        pin.className = 'annotation-pin';
        pin.dataset.annotationId = annotationId;
        pin.textContent = String(indexNumber);
        pin.setAttribute('aria-label', t('chat.annotations_pin_aria', { index: indexNumber }));
        pin.title = t('chat.annotations_pin_aria', { index: indexNumber });
        insertPinAfterMark(createdMarks[createdMarks.length - 1], pin, boundaryEl);
        return true;
    }

    function setAnnotationActiveInDom(annotationId, active) {
        document.querySelectorAll(`mark.annotation-highlight[data-annotation-id="${annotationId}"]`).forEach((m) => {
            m.classList.toggle('is-active', active);
        });
        const pin = document.querySelector(`.annotation-pin[data-annotation-id="${annotationId}"]`);
        if (pin) {
            pin.classList.toggle('is-active', active);
        }
    }

    function unwrapAnnotationFromDom(annotationId) {
        const affectedParents = new Set();
        document.querySelectorAll(`mark.annotation-highlight[data-annotation-id="${annotationId}"]`).forEach((mark) => {
            const parent = mark.parentNode;
            if (!parent) return;
            affectedParents.add(parent);
            while (mark.firstChild) {
                parent.insertBefore(mark.firstChild, mark);
            }
            mark.remove();
        });
        document.querySelectorAll(`.annotation-pin[data-annotation-id="${annotationId}"]`).forEach((pin) => {
            if (pin.parentNode) {
                affectedParents.add(pin.parentNode);
                pin.remove();
            }
        });
        affectedParents.forEach((parent) => {
            if (typeof parent.normalize === 'function') {
                parent.normalize();
            }
        });
    }

    function renumberPinsInDom() {
        state.pending.forEach((item, idx) => {
            const num = idx + 1;
            const pin = document.querySelector(`.annotation-pin[data-annotation-id="${item.id}"]`);
            if (pin) {
                pin.textContent = String(num);
                const aria = t('chat.annotations_pin_aria', { index: num });
                pin.setAttribute('aria-label', aria);
                pin.title = aria;
            }
        });
    }

    function activateContainingMultiAiSlide(el) {
        if (!el || typeof el.closest !== 'function') return;
        const slide = el.closest('.multi-ai-slide');
        if (!slide || slide.classList.contains('active')) return;
        const carousel = slide.closest('.multi-ai-carousel');
        if (!carousel) return;
        const llmId = Number.parseInt(slide.dataset.llmId, 10);
        if (carousel._multiAiApi && typeof carousel._multiAiApi.setActiveSlideByLlmId === 'function' && Number.isFinite(llmId)) {
            carousel._multiAiApi.setActiveSlideByLlmId(llmId);
        }
    }

    function hasVisibleRect(el) {
        if (!el || !el.isConnected || typeof el.getBoundingClientRect !== 'function') return false;
        const r = el.getBoundingClientRect();
        return Boolean(r && (r.width > 0 || r.height > 0));
    }

    function findAnchorElementForAnnotation(annotationId) {
        const pin = document.querySelector(`.annotation-pin[data-annotation-id="${annotationId}"]`);
        if (pin && pin.isConnected) {
            activateContainingMultiAiSlide(pin);
            if (hasVisibleRect(pin)) return pin;
        }
        const mark = document.querySelector(`mark.annotation-highlight[data-annotation-id="${annotationId}"]`);
        if (mark && mark.isConnected) {
            activateContainingMultiAiSlide(mark);
            if (hasVisibleRect(mark)) return mark;
        }
        const trayPill = document.querySelector('#annotation-composer-tray .annotation-composer-pill');
        if (trayPill && trayPill.isConnected) return trayPill;
        return document.getElementById('form-message');
    }

    /* ======================================================================
       Composer Pending Annotations Tray
       ====================================================================== */

    function syncComposerVisibility() {
        const tray = document.getElementById('annotation-composer-tray');
        if (!tray) return;

        const visible = state.pending.length > 0 && isComposerVisibleAndEnabled();
        tray.hidden = !visible;
        if (!visible && state.activePopover && state.activePopover.kind === 'composer') {
            closeListPopover();
        }
    }

    function renderComposerTray() {
        const tray = document.getElementById('annotation-composer-tray');
        if (!tray) return;

        if (state.pending.length === 0) {
            tray.hidden = true;
            tray.innerHTML = '';
            if (state.activePopover && state.activePopover.kind === 'composer') {
                closeListPopover();
            }
            return;
        }

        const count = state.pending.length;
        let pill = tray.querySelector('.annotation-composer-pill');
        if (!pill) {
            tray.innerHTML = '';
            pill = document.createElement('div');
            pill.className = 'annotation-composer-pill';

            const trigger = document.createElement('button');
            trigger.type = 'button';
            trigger.className = 'annotation-composer-pill-trigger';
            trigger.setAttribute('aria-haspopup', 'dialog');
            trigger.setAttribute('aria-expanded', 'false');

            const icon = document.createElement('i');
            icon.className = 'far fa-comment-dots annotation-pill-icon';
            icon.setAttribute('aria-hidden', 'true');

            const label = document.createElement('span');
            label.className = 'annotation-composer-pill-label';

            trigger.append(icon, label);

            const clearBtn = document.createElement('button');
            clearBtn.type = 'button';
            clearBtn.className = 'annotation-composer-clear';
            const clearIcon = document.createElement('i');
            clearIcon.className = 'fas fa-times';
            clearIcon.setAttribute('aria-hidden', 'true');
            clearBtn.appendChild(clearIcon);

            pill.addEventListener('mouseenter', () => {
                if (state.activeEditor) return;
                cancelHoverClose();
                if (state.activePopover && (state.activePopover.kind === 'composer' || state.activePopover.pinned)) {
                    return;
                }
                openComposerListPopover(trigger, false);
            });
            pill.addEventListener('mouseleave', () => {
                if (state.activePopover && state.activePopover.kind === 'composer' && !state.activePopover.pinned) {
                    scheduleHoverClose();
                }
            });

            trigger.addEventListener('click', (e) => {
                e.preventDefault();
                e.stopPropagation();
                if (state.activeEditor) {
                    closeEditorPopover({ commit: state.activeEditor.mode === 'create' });
                }
                if (state.activePopover && state.activePopover.kind === 'composer' && state.activePopover.pinned) {
                    closeListPopover();
                } else {
                    openComposerListPopover(trigger, true);
                }
            });

            clearBtn.addEventListener('click', (e) => {
                e.preventDefault();
                e.stopPropagation();
                clearPending();
                focusComposerWithoutScroll();
            });

            pill.append(trigger, clearBtn);
            tray.appendChild(pill);
        }

        const labelEl = pill.querySelector('.annotation-composer-pill-label');
        if (labelEl) {
            labelEl.textContent = t('chat.annotations_count', { count });
        }
        const clearBtnEl = pill.querySelector('.annotation-composer-clear');
        if (clearBtnEl) {
            const clearLabel = t('chat.annotations_clear_all');
            clearBtnEl.setAttribute('aria-label', clearLabel);
            clearBtnEl.title = clearLabel;
        }

        syncComposerVisibility();

        if (state.activePopover && state.activePopover.kind === 'composer') {
            const trigger = pill.querySelector('.annotation-composer-pill-trigger');
            openComposerListPopover(trigger, state.activePopover.pinned);
        }
    }

    /* ======================================================================
       Add / Edit / Delete Pending Annotations
       ====================================================================== */

    function handleAddToChatClick() {
        const selInfo = state.activeSelection;
        hideSelectionBar();
        if (!selInfo || !canAnnotate()) return;
        if (!selInfo.messageContent || !selInfo.messageContent.isConnected) return;

        if (state.pending.length >= MAX_ANNOTATIONS) {
            showToast(t('chat.annotations_limit_reached', { max: MAX_ANNOTATIONS }));
            return;
        }

        const selectedCpLen = codePointLength(selInfo.selectedText);
        if (selectedCpLen > MAX_SELECTED_TEXT_CHARS) {
            showToast(t('chat_errors.annotations_too_large'));
            return;
        }

        if (totalPendingChars() + selectedCpLen > MAX_TOTAL_CHARS) {
            showToast(t('chat_errors.annotations_too_large'));
            return;
        }

        // Scratchpad single-thread constraint
        const isScratchpad = Boolean(root.AurvekScratchpad && root.AurvekScratchpad.isActive());
        if (isScratchpad) {
            // Reject stale non-scratchpad DOM selections that lack a valid thread container
            if (selInfo.threadId === null) {
                return;
            }
            const activeTid = typeof root.AurvekScratchpad.getActiveThreadId === 'function'
                ? root.AurvekScratchpad.getActiveThreadId()
                : null;
            if (state.pending.length > 0 && (
                state.pendingThreadId !== selInfo.threadId ||
                (activeTid !== null && activeTid !== selInfo.threadId)
            )) {
                notifyScratchpadThreadBlocked();
                return;
            }
            if (state.pending.length === 0) {
                state.pendingThreadId = selInfo.threadId;
                if (typeof root.AurvekScratchpad.anchorThread === 'function') {
                    root.AurvekScratchpad.anchorThread(selInfo.threadId, { focusComposer: false });
                }
            }
        }

        const occurrenceIndex = computeOccurrenceIndex(selInfo.messageContent, selInfo.range, selInfo.selectedText);
        const annotationId = `ann-${state.nextId++}`;
        const indexNumber = state.pending.length + 1;
        const { marks, pin } = wrapRangeWithAnnotation(
            selInfo.range,
            selInfo.messageContent,
            annotationId,
            indexNumber,
            true
        );

        if (marks.length === 0) {
            if (state.pending.length === 0) {
                state.pendingThreadId = null;
            }
            return;
        }

        try {
            root.getSelection?.()?.removeAllRanges();
        } catch (err) {
            // Ignore selection clearing errors in synthetic environments
        }

        if (state.pending.length === 0) {
            const convId = getActiveConversationId();
            state.pendingConversationId = convId !== null && convId !== undefined ? String(convId) : null;
        }

        state.pending.push({
            id: annotationId,
            selected_text: selInfo.selectedText,
            comment: '',
            source_message_id: selInfo.messageId,
            source_thread_id: selInfo.threadId,
            occurrence_index: occurrenceIndex,
        });

        renderComposerTray();
        openEditorPopover('create', annotationId, pin || marks[marks.length - 1]);
    }

    function getRemainingCommentBudget(item) {
        const remainingBudget = Math.max(
            0,
            MAX_TOTAL_CHARS - totalPendingChars(item.id) - codePointLength(item.selected_text)
        );
        return Math.min(MAX_COMMENT_CHARS, remainingBudget);
    }

    function commitEditorTextareaValue(item, textarea, { rejectIfOverBudget = false } = {}) {
        if (!item || !textarea) return true;
        const maxComment = getRemainingCommentBudget(item);
        const cleaned = cleanText(textarea.value);
        if (codePointLength(cleaned) > maxComment) {
            showToast(t('chat_errors.annotations_too_large'));
            if (rejectIfOverBudget) return false;
            item.comment = sliceCodePoints(cleaned, maxComment);
            return true;
        }
        item.comment = cleaned;
        return true;
    }

    function openEditorPopover(mode, annotationId, anchorElOverride = null) {
        if (!canAnnotate()) return;
        const item = state.pending.find((entry) => entry.id === annotationId);
        if (!item) return;

        // Clicking the same pin while its editor is already open keeps unsaved draft intact
        if (state.activeEditor && state.activeEditor.annotationId === annotationId) {
            return;
        }
        if (state.activeEditor && state.activeEditor.annotationId !== annotationId) {
            closeEditorPopover({ commit: false, outsideClick: true });
        }
        closeListPopover();
        hideSelectionBar();

        ensurePortals();
        const pop = state.portals.editorPopover;
        pop.innerHTML = '';
        pop.classList.toggle('is-create', mode === 'create');
        pop.classList.toggle('is-edit', mode === 'edit');
        pop.setAttribute(
            'aria-label',
            mode === 'edit' ? t('chat.annotations_edit') : t('chat.annotations_add_to_chat')
        );

        setAnnotationActiveInDom(annotationId, true);

        const textarea = document.createElement('textarea');
        textarea.className = 'annotation-editor-textarea';
        textarea.rows = mode === 'create' ? 1 : 3;
        textarea.placeholder = t('chat.annotations_comment_placeholder');
        textarea.value = item.comment || '';

        const autoResizeTextarea = () => {
            if (mode !== 'create') return;
            textarea.style.height = 'auto';
            textarea.style.height = `${Math.min(110, Math.max(28, textarea.scrollHeight))}px`;
        };
        textarea.addEventListener('input', autoResizeTextarea);

        const commitAndClose = () => {
            if (!commitEditorTextareaValue(item, textarea, { rejectIfOverBudget: true })) {
                return;
            }
            closeEditorPopover({ commit: true, focusComposer: true, alreadyCommitted: true });
        };

        textarea.addEventListener('keydown', (e) => {
            if (e.isComposing || e.keyCode === 229) return;
            if (e.key === 'Enter' && (!e.shiftKey || e.ctrlKey || e.metaKey)) {
                e.preventDefault();
                e.stopPropagation();
                commitAndClose();
            } else if (e.key === 'Escape') {
                e.preventDefault();
                e.stopPropagation();
                closeEditorPopover({ commit: false, focusComposer: true });
            }
        });

        pop.appendChild(textarea);

        if (mode === 'create') {
            const confirmBtn = document.createElement('button');
            confirmBtn.type = 'button';
            confirmBtn.className = 'annotation-confirm-btn';
            const confirmLabel = t('chat.annotations_confirm');
            confirmBtn.setAttribute('aria-label', confirmLabel);
            confirmBtn.title = confirmLabel;
            const checkIcon = document.createElement('i');
            checkIcon.className = 'fas fa-check';
            checkIcon.setAttribute('aria-hidden', 'true');
            confirmBtn.appendChild(checkIcon);
            confirmBtn.addEventListener('click', (e) => {
                e.preventDefault();
                e.stopPropagation();
                commitAndClose();
            });
            pop.appendChild(confirmBtn);
        } else {
            const footer = document.createElement('div');
            footer.className = 'annotation-editor-footer';

            const deleteBtn = document.createElement('button');
            deleteBtn.type = 'button';
            deleteBtn.className = 'annotation-icon-btn is-danger';
            const delLabel = t('chat.annotations_delete');
            deleteBtn.setAttribute('aria-label', delLabel);
            deleteBtn.title = delLabel;
            const trashIcon = document.createElement('i');
            trashIcon.className = 'far fa-trash-alt';
            trashIcon.setAttribute('aria-hidden', 'true');
            deleteBtn.appendChild(trashIcon);
            deleteBtn.addEventListener('click', (e) => {
                e.preventDefault();
                e.stopPropagation();
                deletePendingAnnotation(annotationId);
                focusComposerWithoutScroll();
            });

            const actions = document.createElement('div');
            actions.className = 'annotation-editor-actions';

            const cancelBtn = document.createElement('button');
            cancelBtn.type = 'button';
            cancelBtn.className = 'annotation-btn-secondary';
            cancelBtn.textContent = t('chat.annotations_cancel');
            cancelBtn.addEventListener('click', (e) => {
                e.preventDefault();
                e.stopPropagation();
                closeEditorPopover({ commit: false, focusComposer: true });
            });

            const saveBtn = document.createElement('button');
            saveBtn.type = 'button';
            saveBtn.className = 'annotation-btn-primary';
            saveBtn.textContent = t('chat.annotations_save');
            saveBtn.addEventListener('click', (e) => {
                e.preventDefault();
                e.stopPropagation();
                commitAndClose();
            });

            actions.append(cancelBtn, saveBtn);
            footer.append(deleteBtn, actions);
            pop.appendChild(footer);
        }

        const anchorEl = anchorElOverride && hasVisibleRect(anchorElOverride)
            ? anchorElOverride
            : findAnchorElementForAnnotation(annotationId);
        const initialRect = anchorEl ? anchorEl.getBoundingClientRect() : null;
        const initiallyVisible = initialRect ? isRectVisibleInChatWindow(initialRect) : true;
        state.activeEditor = { mode, annotationId, anchorEl, anchorVisible: initiallyVisible };

        if (mode === 'edit' && anchorEl && anchorEl.closest('#chat-messages-container')) {
            const r = initialRect || anchorEl.getBoundingClientRect();
            const chatWin = document.getElementById('chat-window');
            const cwRect = chatWin ? chatWin.getBoundingClientRect() : null;
            const vh = root.innerHeight || 768;
            const topBound = cwRect && cwRect.height > 0 ? cwRect.top + 24 : 96;
            const bottomBound = cwRect && cwRect.height > 0 ? cwRect.bottom - 24 : vh - 140;
            if (r.top < topBound || r.bottom > bottomBound) {
                state.ignoreScrollUntil = Date.now() + 1200;
                if (typeof anchorEl.scrollIntoView === 'function') {
                    anchorEl.scrollIntoView({ behavior: 'smooth', block: 'center' });
                }
            }
        }

        repositionEditorPopover();
        autoResizeTextarea();

        try {
            textarea.focus({ preventScroll: true });
        } catch (err) {
            textarea.focus();
        }
        textarea.setSelectionRange(textarea.value.length, textarea.value.length);

        if (mode === 'edit') {
            setTimeout(() => {
                if (state.activeEditor && state.activeEditor.annotationId === annotationId) {
                    repositionEditorPopover();
                }
            }, 260);
        }
    }

    function repositionEditorPopover() {
        if (!state.activeEditor || !state.portals.editorPopover) return;
        const anchorEl = hasVisibleRect(state.activeEditor.anchorEl)
            ? state.activeEditor.anchorEl
            : findAnchorElementForAnnotation(state.activeEditor.annotationId);
        if (!anchorEl) return;
        state.activeEditor.anchorEl = anchorEl;
        positionPortal(state.portals.editorPopover, anchorEl.getBoundingClientRect(), {
            placement: 'top',
            align: 'center',
            gap: 10,
        });
    }

    function closeEditorPopover(options = {}) {
        const current = state.activeEditor;
        if (!current) return;
        const { commit = false, focusComposer = false, outsideClick = false, alreadyCommitted = false } = options;

        const pop = state.portals.editorPopover;
        const textarea = pop?.querySelector('.annotation-editor-textarea');
        const item = state.pending.find((entry) => entry.id === current.annotationId);

        state.activeEditor = null;
        if (pop) {
            pop.hidden = true;
            pop.innerHTML = '';
        }

        if (item) {
            if (current.mode === 'create') {
                if (commit || outsideClick) {
                    if (!alreadyCommitted) {
                        commitEditorTextareaValue(item, textarea);
                    }
                    setAnnotationActiveInDom(item.id, false);
                    renderComposerTray();
                } else {
                    deletePendingAnnotation(item.id);
                }
            } else {
                if (commit && !alreadyCommitted) {
                    commitEditorTextareaValue(item, textarea);
                }
                setAnnotationActiveInDom(item.id, false);
                renderComposerTray();
            }
        }

        if (focusComposer) {
            focusComposerWithoutScroll();
        }
    }

    function deletePendingAnnotation(annotationId) {
        const idx = state.pending.findIndex((entry) => entry.id === annotationId);
        if (idx === -1) return;

        if (state.activeEditor && state.activeEditor.annotationId === annotationId) {
            state.activeEditor = null;
            if (state.portals.editorPopover) {
                state.portals.editorPopover.hidden = true;
                state.portals.editorPopover.innerHTML = '';
            }
        }

        state.pending.splice(idx, 1);
        unwrapAnnotationFromDom(annotationId);
        renumberPinsInDom();

        if (state.pending.length === 0) {
            state.pendingThreadId = null;
            state.pendingConversationId = null;
        }
        renderComposerTray();
    }

    function clearPending() {
        if (state.activeEditor) {
            state.activeEditor = null;
            if (state.portals.editorPopover) {
                state.portals.editorPopover.hidden = true;
                state.portals.editorPopover.innerHTML = '';
            }
        }
        for (const item of state.pending) {
            unwrapAnnotationFromDom(item.id);
        }
        state.pending = [];
        state.pendingThreadId = null;
        state.pendingConversationId = null;
        hideSelectionBar();
        closeListPopover();
        renderComposerTray();
    }

    /* ======================================================================
       List & Single-Ref Popovers (Composer, Sent Pill, Bot Annotation N Chip)
       ====================================================================== */

    function buildAnnotationSection(labelText, valueText, isMuted = false) {
        const sec = document.createElement('div');
        sec.className = 'annotation-popover-section';

        const lbl = document.createElement('div');
        lbl.className = 'annotation-popover-label';
        lbl.textContent = labelText;

        const val = document.createElement('div');
        val.className = isMuted ? 'annotation-popover-value is-muted' : 'annotation-popover-value';
        val.textContent = valueText;

        sec.append(lbl, val);
        return sec;
    }

    function buildPopoverItemRow(item, displayIndex, editable) {
        const row = document.createElement('div');
        row.className = 'annotation-popover-item';

        if (displayIndex !== null) {
            const idxEl = document.createElement('div');
            idxEl.className = 'annotation-popover-index';
            idxEl.textContent = `${displayIndex}.`;
            row.appendChild(idxEl);
        }

        const body = document.createElement('div');
        body.className = 'annotation-popover-body';
        body.appendChild(buildAnnotationSection(t('chat.annotations_selected_text'), item.selected_text));

        const hasComment = Boolean(item.comment && item.comment.trim());
        body.appendChild(
            buildAnnotationSection(
                t('chat.annotations_user_comment'),
                hasComment ? item.comment : t('chat.annotations_no_comment'),
                !hasComment
            )
        );
        row.appendChild(body);

        if (editable) {
            const actions = document.createElement('div');
            actions.className = 'annotation-popover-item-actions';

            const editBtn = document.createElement('button');
            editBtn.type = 'button';
            editBtn.className = 'annotation-icon-btn';
            const editLabel = t('chat.annotations_edit');
            editBtn.setAttribute('aria-label', editLabel);
            editBtn.title = editLabel;
            const editIcon = document.createElement('i');
            editIcon.className = 'fas fa-pencil-alt';
            editIcon.setAttribute('aria-hidden', 'true');
            editBtn.appendChild(editIcon);
            editBtn.addEventListener('click', (e) => {
                e.preventDefault();
                e.stopPropagation();
                openEditorPopover('edit', item.id);
            });

            const delBtn = document.createElement('button');
            delBtn.type = 'button';
            delBtn.className = 'annotation-icon-btn is-danger';
            const delLabel = t('chat.annotations_delete');
            delBtn.setAttribute('aria-label', delLabel);
            delBtn.title = delLabel;
            const delIcon = document.createElement('i');
            delIcon.className = 'far fa-trash-alt';
            delIcon.setAttribute('aria-hidden', 'true');
            delBtn.appendChild(delIcon);
            delBtn.addEventListener('click', (e) => {
                e.preventDefault();
                e.stopPropagation();
                deletePendingAnnotation(item.id);
            });

            actions.append(editBtn, delBtn);
            row.appendChild(actions);
        }

        return row;
    }

    function setTriggerOpenState(triggerEl, isOpen) {
        if (!triggerEl) return;
        triggerEl.setAttribute('aria-expanded', isOpen ? 'true' : 'false');
        const pillWrap = triggerEl.closest('.annotation-composer-pill');
        if (pillWrap) {
            pillWrap.classList.toggle('is-open', isOpen);
        } else {
            triggerEl.classList.toggle('is-open', isOpen);
        }
    }

    function closeListPopover() {
        cancelHoverClose();
        if (state.activePopover?.triggerEl) {
            setTriggerOpenState(state.activePopover.triggerEl, false);
        }
        state.activePopover = null;
        if (state.portals.listPopover) {
            state.portals.listPopover.hidden = true;
            state.portals.listPopover.innerHTML = '';
        }
    }

    function openComposerListPopover(triggerEl, pinned) {
        if (!triggerEl || state.pending.length === 0) {
            closeListPopover();
            return;
        }
        ensurePortals();
        if (state.activePopover?.triggerEl && state.activePopover.triggerEl !== triggerEl) {
            setTriggerOpenState(state.activePopover.triggerEl, false);
        }

        const pop = state.portals.listPopover;
        pop.innerHTML = '';
        pop.setAttribute('aria-label', t('chat.annotations_list_aria'));
        state.pending.forEach((item, idx) => {
            pop.appendChild(buildPopoverItemRow(item, idx + 1, true));
        });

        state.activePopover = {
            kind: 'composer',
            triggerEl,
            messageEl: null,
            slideLlmId: null,
            annotationIndex: null,
            chipOrdinal: 0,
            pinned: Boolean(pinned),
            items: null,
        };
        setTriggerOpenState(triggerEl, true);
        positionPortal(pop, triggerEl.getBoundingClientRect(), {
            placement: 'top',
            align: 'start',
            gap: 8,
        });
    }

    function openMessageAnnotationsPopover(triggerEl, annotations, pinned) {
        if (!triggerEl || !Array.isArray(annotations) || annotations.length === 0) {
            closeListPopover();
            return;
        }
        ensurePortals();
        if (state.activePopover?.triggerEl && state.activePopover.triggerEl !== triggerEl) {
            setTriggerOpenState(state.activePopover.triggerEl, false);
        }

        const pop = state.portals.listPopover;
        pop.innerHTML = '';
        pop.setAttribute('aria-label', t('chat.annotations_list_aria'));
        annotations.forEach((item, idx) => {
            const displayIdx = Number.isInteger(item.index) && item.index > 0 ? item.index : idx + 1;
            pop.appendChild(buildPopoverItemRow(item, displayIdx, false));
        });

        state.activePopover = {
            kind: 'message',
            triggerEl,
            messageEl: triggerEl.closest('.message'),
            slideLlmId: null,
            annotationIndex: null,
            chipOrdinal: 0,
            pinned: Boolean(pinned),
            items: annotations,
        };
        setTriggerOpenState(triggerEl, true);
        positionPortal(pop, triggerEl.getBoundingClientRect(), {
            placement: 'top',
            align: 'end',
            gap: 8,
        });
    }

    function openRefChipPopover(chipEl, item, pinned) {
        if (!chipEl || !item) {
            closeListPopover();
            return;
        }
        ensurePortals();
        if (state.activePopover?.triggerEl && state.activePopover.triggerEl !== chipEl) {
            setTriggerOpenState(state.activePopover.triggerEl, false);
        }

        const pop = state.portals.listPopover;
        pop.innerHTML = '';
        pop.setAttribute('aria-label', t('chat.annotations_item_label', { index: item.index }));
        pop.appendChild(buildPopoverItemRow(item, null, false));

        const messageEl = chipEl.closest('.message');
        const slideEl = chipEl.closest('.multi-ai-slide');
        const slideLlmId = slideEl ? (slideEl.dataset.llmId || null) : null;
        const scopeRoot = slideEl || messageEl;
        let chipOrdinal = 0;
        if (scopeRoot) {
            const matchingChips = Array.from(
                scopeRoot.querySelectorAll(`.annotation-ref-chip[data-annotation-index="${item.index}"]`)
            );
            const idx = matchingChips.indexOf(chipEl);
            if (idx >= 0) chipOrdinal = idx;
        }

        state.activePopover = {
            kind: 'ref',
            triggerEl: chipEl,
            messageEl,
            slideLlmId,
            annotationIndex: item.index,
            chipOrdinal,
            pinned: Boolean(pinned),
            items: [item],
        };
        setTriggerOpenState(chipEl, true);
        positionPortal(pop, chipEl.getBoundingClientRect(), {
            placement: 'bottom',
            align: 'start',
            gap: 6,
        });
    }

    function dismissPopovers() {
        hideSelectionBar();
        closeListPopover();
        if (state.activeEditor) {
            closeEditorPopover({ commit: false, outsideClick: true });
        }
    }

    /* ======================================================================
       Sent User Pill & Bot Inline Annotation Reference Chips
       ====================================================================== */

    function renderMessageAnnotationsHeader(messageEl, annotations) {
        if (!messageEl) return null;
        const normalized = normalizeAnnotationsList(annotations);
        if (normalized.length === 0) return null;

        let contentEl = messageEl.querySelector('.message-content');
        if (!contentEl) {
            // Attachment upload echoes append directly to .message.user without .message-content;
            // wrap existing children in .message-content so flex-row themes stack the pill cleanly above.
            if (!messageEl.classList?.contains('message')) return null;
            contentEl = document.createElement('div');
            contentEl.className = 'message-content';
            while (messageEl.firstChild) {
                contentEl.appendChild(messageEl.firstChild);
            }
            messageEl.appendChild(contentEl);
        }

        const existing = contentEl.querySelector(':scope > .message-annotations-header');
        if (existing) existing.remove();

        const header = document.createElement('div');
        header.className = 'message-annotations-header';

        const pill = document.createElement('button');
        pill.type = 'button';
        pill.className = 'message-annotations-pill';
        pill.setAttribute('aria-haspopup', 'dialog');
        pill.setAttribute('aria-expanded', 'false');
        pill._annotationsData = normalized;

        const icon = document.createElement('i');
        icon.className = 'far fa-comment-dots annotation-pill-icon';
        icon.setAttribute('aria-hidden', 'true');

        const label = document.createElement('span');
        label.className = 'message-annotations-pill-label';
        label.textContent = t('chat.annotations_count', { count: normalized.length });

        pill.append(icon, label);
        header.appendChild(pill);

        const firstBodyChild = Array.from(contentEl.children).find((child) => (
            !child.classList.contains('message-phone-provenance') &&
            !child.classList.contains('message-channel-provenance') &&
            !child.classList.contains('message-interruption-state')
        ));
        if (firstBodyChild) {
            contentEl.insertBefore(header, firstBodyChild);
        } else {
            contentEl.appendChild(header);
        }

        const hasBody = Boolean(contentEl.querySelector('p, img, video, .chat-pdf-attachment, .chat-text-attachment'));
        messageEl.classList.toggle('has-annotations-only', !hasBody);

        return header;
    }

    function buildReferencedMap(referencedAnnotations) {
        const map = new Map();
        const normalized = normalizeAnnotationsList(referencedAnnotations);
        for (const item of normalized) {
            map.set(item.index, item);
        }
        return map;
    }

    function enhanceAssistantAnnotations(containerEl, referencedAnnotations) {
        if (!containerEl) return;
        const refMap = buildReferencedMap(referencedAnnotations);
        if (refMap.size === 0) return;

        const messageEl = containerEl.closest('.message');
        if (messageEl) {
            messageEl._referencedAnnotationsMap = refMap;
        }

        const matchingNodes = [];
        const walker = document.createTreeWalker(containerEl, NodeFilter.SHOW_TEXT, null);
        let node = walker.nextNode();
        while (node) {
            const val = node.nodeValue;
            if (val && val.includes('[[')) {
                const parentEl = node.parentElement;
                if (!parentEl || !parentEl.closest(EXCLUDED_CHIP_WALK_SELECTOR)) {
                    ANNOTATION_MARKER_RE.lastIndex = 0;
                    if (ANNOTATION_MARKER_RE.test(val)) {
                        matchingNodes.push(node);
                    }
                }
            }
            node = walker.nextNode();
        }

        for (const textNode of matchingNodes) {
            const text = textNode.nodeValue || '';
            const frag = document.createDocumentFragment();
            let lastIndex = 0;
            let replacedAny = false;

            ANNOTATION_MARKER_RE.lastIndex = 0;
            let match = ANNOTATION_MARKER_RE.exec(text);
            while (match) {
                const idxNum = Number.parseInt(match[1], 10);
                const refItem = refMap.get(idxNum);
                if (refItem) {
                    if (match.index > lastIndex) {
                        frag.appendChild(document.createTextNode(text.slice(lastIndex, match.index)));
                    }
                    const chip = document.createElement('button');
                    chip.type = 'button';
                    chip.className = 'annotation-ref-chip';
                    chip.dataset.annotationIndex = String(idxNum);
                    chip.setAttribute('aria-haspopup', 'dialog');
                    chip.setAttribute('aria-expanded', 'false');
                    chip.textContent = t('chat.annotations_item_label', { index: idxNum });
                    chip._annotationRef = refItem;
                    frag.appendChild(chip);

                    lastIndex = match.index + match[0].length;
                    replacedAny = true;
                }
                match = ANNOTATION_MARKER_RE.exec(text);
            }

            if (replacedAny && textNode.parentNode) {
                if (lastIndex < text.length) {
                    frag.appendChild(document.createTextNode(text.slice(lastIndex)));
                }
                textNode.parentNode.replaceChild(frag, textNode);
            }
        }

        // Rebind open ref popover ONLY if its previous trigger was detached by this container's re-render
        if (
            state.activePopover &&
            state.activePopover.kind === 'ref' &&
            messageEl &&
            state.activePopover.messageEl === messageEl &&
            !state.activePopover.triggerEl?.isConnected
        ) {
            const slideEl = containerEl.closest('.multi-ai-slide');
            const containerSlideId = slideEl ? (slideEl.dataset.llmId || null) : null;
            if (state.activePopover.slideLlmId === containerSlideId) {
                const candidates = containerEl.querySelectorAll(
                    `.annotation-ref-chip[data-annotation-index="${state.activePopover.annotationIndex}"]`
                );
                const liveChip = candidates[state.activePopover.chipOrdinal] || candidates[0] || null;
                if (liveChip && hasVisibleRect(liveChip)) {
                    state.activePopover.triggerEl = liveChip;
                    setTriggerOpenState(liveChip, true);
                    positionPortal(state.portals.listPopover, liveChip.getBoundingClientRect(), {
                        placement: 'bottom',
                        align: 'start',
                        gap: 6,
                    });
                } else {
                    closeListPopover();
                }
            }
        }
    }

    /* ======================================================================
       Clean Text Extraction & Copy/TTS Formatting
       ====================================================================== */

    function getCleanElementText(element) {
        if (!element) return '';
        const clone = element.cloneNode(true);
        clone.querySelectorAll(
            '.annotation-pin, .message-annotations-header, .user-msg-toggle, .code-block-toggle'
        ).forEach((el) => el.remove());
        return typeof clone.textContent === 'string' ? clone.textContent : '';
    }

    function formatTextForCopyOrTts(text, referencedAnnotations = null) {
        if (typeof text !== 'string' || !text.includes('[[')) return text || '';
        const refMap = buildReferencedMap(referencedAnnotations);
        if (refMap.size === 0) return text;
        return text.split(FENCE_OR_INLINE_CODE_RE).map((segment, idx) => {
            if (idx % 2 === 1) return segment;
            return segment.replace(ANNOTATION_MARKER_RE, (full, numStr) => {
                const n = Number.parseInt(numStr, 10);
                if (!refMap.has(n)) return full;
                return t('chat.annotations_item_label', { index: n });
            });
        }).join('');
    }

    function formatUserAnnotationsForCopyOrTts(text, annotations) {
        const normalized = normalizeAnnotationsList(annotations);
        const body = typeof text === 'string' ? text.trim() : '';
        if (normalized.length === 0) return body;

        const selectedLabel = t('chat.annotations_selected_text');
        const commentLabel = t('chat.annotations_user_comment');
        const lines = normalized.map((item) => {
            const header = `${t('chat.annotations_item_label', { index: item.index })}`;
            const parts = [`${header}\n${selectedLabel} ${item.selected_text}`];
            if (item.comment) {
                parts.push(`${commentLabel} ${item.comment}`);
            }
            return parts.join('\n');
        });
        const formatted = lines.join('\n\n');
        return body ? `${formatted}\n\n${body}` : formatted;
    }

    /* ======================================================================
       Send Payload Snapshot & Failure Restore
       ====================================================================== */

    function validateBeforeSend() {
        if (!state.activeEditor) return true;
        const pop = state.portals.editorPopover;
        const textarea = pop?.querySelector('.annotation-editor-textarea');
        const item = state.pending.find((entry) => entry.id === state.activeEditor.annotationId);
        if (!item || !textarea) return true;
        return commitEditorTextareaValue(item, textarea, { rejectIfOverBudget: true });
    }

    function takePendingForSend(expectedConversationId = null) {
        if (state.activeEditor) {
            if (!validateBeforeSend()) return null;
            closeEditorPopover({ commit: true, alreadyCommitted: true });
        }
        if (state.pending.length === 0) return null;

        if (
            expectedConversationId !== null &&
            expectedConversationId !== undefined &&
            state.pendingConversationId !== null &&
            String(expectedConversationId) !== String(state.pendingConversationId)
        ) {
            clearPending();
            return null;
        }

        const payload = state.pending.map((item) => {
            const entry = {
                selected_text: item.selected_text,
                comment: item.comment,
            };
            if (item.source_message_id !== null && item.source_message_id !== undefined) {
                entry.source_message_id = item.source_message_id;
            }
            return entry;
        });

        const snapshot = {
            payload,
            items: state.pending.map((item) => ({ ...item })),
            threadId: state.pendingThreadId,
            conversationId: state.pendingConversationId,
        };

        clearPending();
        return snapshot;
    }

    function restorePendingSnapshot(snapshot) {
        if (!snapshot || !Array.isArray(snapshot.items) || snapshot.items.length === 0) return;
        if (state.pending.length > 0) return;

        const currentConvId = getActiveConversationId();
        if (
            snapshot.conversationId !== null &&
            snapshot.conversationId !== undefined &&
            currentConvId !== null &&
            currentConvId !== undefined &&
            String(snapshot.conversationId) !== String(currentConvId)
        ) {
            return;
        }

        state.pendingConversationId = currentConvId !== null && currentConvId !== undefined
            ? String(currentConvId)
            : (snapshot.conversationId || null);

        state.pending = snapshot.items.map((item) => ({
            id: `ann-${state.nextId++}`,
            selected_text: cleanText(String(item.selected_text || ''), MAX_SELECTED_TEXT_CHARS),
            comment: cleanText(String(item.comment || ''), MAX_COMMENT_CHARS),
            source_message_id: parsePositiveMessageId(item.source_message_id),
            source_thread_id: Number.isInteger(item.source_thread_id) ? item.source_thread_id : null,
            occurrence_index: Number.isInteger(item.occurrence_index) ? item.occurrence_index : 0,
        })).filter((item) => item.selected_text.length > 0);

        if (snapshot.threadId && root.AurvekScratchpad?.isActive?.()) {
            state.pendingThreadId = snapshot.threadId;
            root.AurvekScratchpad.anchorThread?.(snapshot.threadId, { focusComposer: false });
        } else {
            state.pendingThreadId = null;
        }

        // Re-wrap pins/highlights in DOM (search all sibling bubbles sharing data-message-id)
        const container = document.getElementById('chat-messages-container');
        if (container) {
            state.pending.forEach((item, idx) => {
                if (!item.source_message_id) return;
                const msgEls = container.querySelectorAll(`.message[data-message-id="${item.source_message_id}"]`);
                for (const msgEl of msgEls) {
                    if (rewrapTextInMessage(msgEl, item.selected_text, item.id, idx + 1, item.occurrence_index)) {
                        break;
                    }
                }
            });
        }

        renderComposerTray();
    }

    /* ======================================================================
       Language Change Live Refresh
       ====================================================================== */

    function refreshLocalizedUi() {
        if (state.portals.selectionBar) {
            const lbl = state.portals.selectionBar.querySelector('.annotation-selection-btn-label');
            if (lbl) lbl.textContent = t('chat.annotations_add_to_chat');
        }

        // Refresh open editor labels in place without losing textarea contents
        if (state.activeEditor && state.portals.editorPopover && !state.portals.editorPopover.hidden) {
            const pop = state.portals.editorPopover;
            pop.setAttribute(
                'aria-label',
                state.activeEditor.mode === 'edit' ? t('chat.annotations_edit') : t('chat.annotations_add_to_chat')
            );
            const ta = pop.querySelector('.annotation-editor-textarea');
            if (ta) ta.placeholder = t('chat.annotations_comment_placeholder');
            const confirmBtn = pop.querySelector('.annotation-confirm-btn');
            if (confirmBtn) {
                const lbl = t('chat.annotations_confirm');
                confirmBtn.setAttribute('aria-label', lbl);
                confirmBtn.title = lbl;
            }
            const delBtn = pop.querySelector('.annotation-icon-btn.is-danger');
            if (delBtn) {
                const lbl = t('chat.annotations_delete');
                delBtn.setAttribute('aria-label', lbl);
                delBtn.title = lbl;
            }
            const cancelBtn = pop.querySelector('.annotation-btn-secondary');
            if (cancelBtn) cancelBtn.textContent = t('chat.annotations_cancel');
            const saveBtn = pop.querySelector('.annotation-btn-primary');
            if (saveBtn) saveBtn.textContent = t('chat.annotations_save');
        }

        renumberPinsInDom();
        renderComposerTray();

        document.querySelectorAll('.message-annotations-pill').forEach((pill) => {
            const items = pill._annotationsData;
            if (!Array.isArray(items)) return;
            const lbl = pill.querySelector('.message-annotations-pill-label');
            if (lbl) lbl.textContent = t('chat.annotations_count', { count: items.length });
        });

        document.querySelectorAll('.annotation-ref-chip').forEach((chip) => {
            const idx = Number.parseInt(chip.dataset.annotationIndex, 10);
            if (Number.isInteger(idx) && idx > 0) {
                chip.textContent = t('chat.annotations_item_label', { index: idx });
            }
        });

        if (state.activePopover && state.activePopover.triggerEl?.isConnected) {
            const pop = state.activePopover;
            if (pop.kind === 'composer') {
                openComposerListPopover(pop.triggerEl, pop.pinned);
            } else if (pop.kind === 'message' && pop.items) {
                openMessageAnnotationsPopover(pop.triggerEl, pop.items, pop.pinned);
            } else if (pop.kind === 'ref' && pop.items?.[0]) {
                openRefChipPopover(pop.triggerEl, pop.items[0], pop.pinned);
            }
        }
    }

    /* ======================================================================
       Global Event Delegation & Observers
       ====================================================================== */

    function bindEvents() {
        ensurePortals();

        const usePointer = typeof PointerEvent !== 'undefined';
        const downEvent = usePointer ? 'pointerdown' : 'mousedown';
        const upEvent = usePointer ? 'pointerup' : 'mouseup';

        document.addEventListener(upEvent, (e) => {
            state.isPointerDown = false;
            if (e.target && typeof e.target.closest === 'function' && e.target.closest('.annotation-portal')) {
                return;
            }
            setTimeout(evaluateCurrentSelection, 10);
        });

        if (usePointer) {
            document.addEventListener('pointercancel', () => {
                state.isPointerDown = false;
            });
        }

        root.addEventListener('blur', () => {
            state.isPointerDown = false;
        });

        document.addEventListener('keyup', (e) => {
            if (e.key === 'Shift' || e.key.startsWith('Arrow') || e.key === 'Home' || e.key === 'End') {
                setTimeout(evaluateCurrentSelection, 10);
            }
        });

        document.addEventListener('selectionchange', () => {
            if (state.selectionTimer) clearTimeout(state.selectionTimer);
            state.selectionTimer = setTimeout(() => {
                state.selectionTimer = null;
                if (state.isPointerDown) return;
                const sel = root.getSelection ? root.getSelection() : null;
                if (!sel || sel.isCollapsed) {
                    hideSelectionBar();
                    return;
                }
                evaluateCurrentSelection();
            }, SELECTION_DEBOUNCE_MS);
        });

        // Capture-phase Escape handler: respects IME composition and open modals
        document.addEventListener('keydown', (e) => {
            if (e.key !== 'Escape' || e.isComposing || e.keyCode === 229) return;
            if (document.querySelector('.modal.show, dialog[open]')) return;

            const hasEditor = Boolean(state.activeEditor);
            const hasList = Boolean(state.activePopover);
            const hasSelectionBar = Boolean(state.portals.selectionBar && !state.portals.selectionBar.hidden);
            if (!hasEditor && !hasList && !hasSelectionBar) return;

            e.preventDefault();
            e.stopImmediatePropagation();

            if (hasEditor) {
                closeEditorPopover({ commit: false, focusComposer: true });
            } else if (hasList) {
                closeListPopover();
            } else if (hasSelectionBar) {
                hideSelectionBar();
            }
        }, true);

        // Outside pointerdown dismissal
        document.addEventListener(downEvent, (e) => {
            state.isPointerDown = true;
            const target = e.target;
            if (!target || typeof target.closest !== 'function') return;

            if (target.closest('.annotation-portal')) return;

            if (state.activeEditor) {
                if (!target.closest('.annotation-pin') && !target.closest('#send-button')) {
                    closeEditorPopover({ commit: false, outsideClick: true });
                }
            }

            if (state.activePopover) {
                const insideTrigger = state.activePopover.triggerEl &&
                    (target === state.activePopover.triggerEl || state.activePopover.triggerEl.contains(target));
                const insideComposerPill = state.activePopover.kind === 'composer' &&
                    target.closest('.annotation-composer-pill');
                if (!insideTrigger && !insideComposerPill) {
                    closeListPopover();
                }
            }

            if (state.portals.selectionBar && !state.portals.selectionBar.hidden) {
                hideSelectionBar();
            }
        });

        // Delegated interactions inside #chat-messages-container
        const messagesContainer = document.getElementById('chat-messages-container');
        if (messagesContainer) {
            messagesContainer.addEventListener('click', (e) => {
                const target = e.target;
                if (!target || typeof target.closest !== 'function') return;

                const pin = target.closest('.annotation-pin');
                if (pin) {
                    e.preventDefault();
                    e.stopPropagation();
                    const annId = pin.dataset.annotationId;
                    if (annId) {
                        openEditorPopover('edit', annId, pin);
                    }
                    return;
                }

                const msgPill = target.closest('.message-annotations-pill');
                if (msgPill) {
                    e.preventDefault();
                    e.stopPropagation();
                    const items = msgPill._annotationsData;
                    if (
                        state.activePopover &&
                        state.activePopover.kind === 'message' &&
                        state.activePopover.triggerEl === msgPill &&
                        state.activePopover.pinned
                    ) {
                        closeListPopover();
                    } else if (Array.isArray(items) && items.length > 0) {
                        openMessageAnnotationsPopover(msgPill, items, true);
                    }
                    return;
                }

                const refChip = target.closest('.annotation-ref-chip');
                if (refChip) {
                    e.preventDefault();
                    e.stopPropagation();
                    const refItem = resolveRefChipItem(refChip);
                    if (
                        state.activePopover &&
                        state.activePopover.kind === 'ref' &&
                        state.activePopover.triggerEl === refChip &&
                        state.activePopover.pinned
                    ) {
                        closeListPopover();
                    } else if (refItem) {
                        openRefChipPopover(refChip, refItem, true);
                    }
                }
            });

            messagesContainer.addEventListener('mouseover', (e) => {
                const target = e.target;
                if (!target || typeof target.closest !== 'function') return;
                if (state.activeEditor) return;

                const msgPill = target.closest('.message-annotations-pill');
                if (msgPill) {
                    if (e.relatedTarget && msgPill.contains(e.relatedTarget)) return;
                    cancelHoverClose();
                    if (state.activePopover && state.activePopover.triggerEl === msgPill) return;
                    if (state.activePopover && state.activePopover.pinned) return;
                    const items = msgPill._annotationsData;
                    if (Array.isArray(items) && items.length > 0) {
                        openMessageAnnotationsPopover(msgPill, items, false);
                    }
                    return;
                }

                const refChip = target.closest('.annotation-ref-chip');
                if (refChip) {
                    if (e.relatedTarget && refChip.contains(e.relatedTarget)) return;
                    cancelHoverClose();
                    if (state.activePopover && state.activePopover.triggerEl === refChip) return;
                    if (state.activePopover && state.activePopover.pinned) return;
                    const refItem = resolveRefChipItem(refChip);
                    if (refItem) {
                        openRefChipPopover(refChip, refItem, false);
                    }
                }
            });

            messagesContainer.addEventListener('mouseout', (e) => {
                const target = e.target;
                if (!target || typeof target.closest !== 'function') return;

                const trigger = target.closest('.message-annotations-pill, .annotation-ref-chip');
                if (!trigger) return;
                if (e.relatedTarget && trigger.contains(e.relatedTarget)) return;
                if (state.activePopover && !state.activePopover.pinned && state.activePopover.triggerEl === trigger) {
                    scheduleHoverClose();
                }
            });
        }

        // Scroll & resize handling
        const chatWindow = document.getElementById('chat-window');
        if (chatWindow) {
            chatWindow.addEventListener('scroll', () => {
                hideSelectionBar();
                if (state.activePopover && state.activePopover.kind !== 'composer') {
                    const trig = state.activePopover.triggerEl;
                    if (trig && trig.isConnected) {
                        const rect = trig.getBoundingClientRect();
                        if (isRectVisibleInChatWindow(rect) && (state.activePopover.pinned || isStreamingActive())) {
                            const kind = state.activePopover.kind;
                            positionPortal(state.portals.listPopover, rect, {
                                placement: kind === 'ref' ? 'bottom' : 'top',
                                align: kind === 'message' ? 'end' : 'start',
                                gap: kind === 'ref' ? 6 : 8,
                            });
                        } else {
                            closeListPopover();
                        }
                    } else {
                        closeListPopover();
                    }
                }
                if (state.activeEditor) {
                    const anchor = state.activeEditor.anchorEl;
                    if (anchor && anchor.closest('#chat-messages-container')) {
                        const visibleNow = isRectVisibleInChatWindow(anchor.getBoundingClientRect());
                        if (visibleNow) {
                            state.activeEditor.anchorVisible = true;
                        } else if (Date.now() >= state.ignoreScrollUntil) {
                            closeEditorPopover({ commit: false, outsideClick: true });
                            return;
                        }
                    }
                    repositionEditorPopover();
                }
            }, { passive: true });
        }

        root.addEventListener('resize', () => {
            hideSelectionBar();
            if (state.activePopover && state.activePopover.triggerEl?.isConnected) {
                const kind = state.activePopover.kind;
                const align = kind === 'message' ? 'end' : 'start';
                const placement = kind === 'ref' ? 'bottom' : 'top';
                positionPortal(state.portals.listPopover, state.activePopover.triggerEl.getBoundingClientRect(), {
                    placement,
                    align,
                    gap: kind === 'ref' ? 6 : 8,
                });
            }
            if (state.activeEditor) {
                repositionEditorPopover();
            }
        }, { passive: true });

        // Observe composer visibility/disable changes (recording, balance, locked, embed presentation)
        if (typeof MutationObserver === 'function') {
            state.composerObserver = new MutationObserver(() => {
                syncComposerVisibility();
                if (!isComposerVisibleAndEnabled()) {
                    dismissPopovers();
                }
            });
            ['message-input-container', 'form-message', 'audio-recording-controls', 'message-text'].forEach((id) => {
                const el = document.getElementById(id);
                if (el) {
                    state.composerObserver.observe(el, {
                        attributes: true,
                        attributeFilter: ['class', 'style', 'disabled', 'data-disabled', 'hidden'],
                    });
                }
            });
            if (document.documentElement) {
                state.composerObserver.observe(document.documentElement, {
                    attributes: true,
                    attributeFilter: ['data-embed-presentation'],
                });
            }

            const sidebar = document.getElementById('sidebar');
            if (sidebar) {
                state.sidebarObserver = new MutationObserver(() => {
                    if (sidebar.classList.contains('active')) {
                        dismissPopovers();
                    }
                });
                state.sidebarObserver.observe(sidebar, {
                    attributes: true,
                    attributeFilter: ['class'],
                });
            }
        }

        if (root.AurvekI18n && typeof root.AurvekI18n.onChange === 'function') {
            root.AurvekI18n.onChange(() => {
                refreshLocalizedUi();
            });
        }
    }

    function resolveRefChipItem(chipEl) {
        if (!chipEl) return null;
        if (chipEl._annotationRef) return chipEl._annotationRef;
        const msgEl = chipEl.closest('.message');
        const idx = Number.parseInt(chipEl.dataset.annotationIndex, 10);
        if (msgEl?._referencedAnnotationsMap && Number.isInteger(idx)) {
            return msgEl._referencedAnnotationsMap.get(idx) || null;
        }
        return null;
    }

    function hasOpenPortal() {
        return Boolean(
            state.activeEditor ||
            state.activePopover ||
            (state.portals.selectionBar && !state.portals.selectionBar.hidden)
        );
    }

    function init() {
        if (state.initialized) return;
        state.initialized = true;
        bindEvents();
        renderComposerTray();
    }

    const api = {
        MAX_ANNOTATIONS,
        MAX_SELECTED_TEXT_CHARS,
        MAX_COMMENT_CHARS,
        MAX_TOTAL_CHARS,
        init,
        canAnnotate,
        hasPending: () => state.pending.length > 0,
        hasOpenPortal,
        getPendingCount: () => state.pending.length,
        getPending: () => state.pending.map((item) => ({ ...item })),
        getPendingThreadId: () => state.pendingThreadId,
        getPendingConversationId: () => state.pendingConversationId,
        notifyScratchpadThreadBlocked,
        validateBeforeSend,
        takePendingForSend,
        restorePendingSnapshot,
        clearPending,
        dismissPopovers,
        syncComposerVisibility,
        renderMessageAnnotationsHeader,
        enhanceAssistantAnnotations,
        getCleanElementText,
        formatTextForCopyOrTts,
        formatUserAnnotationsForCopyOrTts,
        refreshLocalizedUi,
        _internal: {
            cleanText,
            codePointLength,
            sliceCodePoints,
            normalizeAnnotationsList,
            extractCleanRangeText,
            inspectSelectionRange,
            wrapRangeWithAnnotation,
            rewrapTextInMessage,
            unwrapAnnotationFromDom,
            handleAddToChatClick,
            openEditorPopover,
            closeEditorPopover,
            deletePendingAnnotation,
            state,
        },
    };

    root.AurvekAnnotations = api;

    if (typeof document !== 'undefined') {
        if (document.readyState === 'loading') {
            document.addEventListener('DOMContentLoaded', init);
        } else {
            init();
        }
    }

    if (typeof module !== 'undefined' && module.exports) {
        module.exports = api;
    }
})(typeof window !== 'undefined' ? window : globalThis);
