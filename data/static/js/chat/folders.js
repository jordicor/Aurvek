/* folders.js - Chat Folders Management */

let chatFolders = [];
let currentEditingFolderId = null;
let currentMovingConversationId = null;
let currentSelectedFolderId = null; // Track currently selected folder for new chat creation
const folderText = (key, params) => AurvekI18n.t(`chat_widgets.folders.${key}`, params);

function getActiveConversationFolderId() {
    const selected = window.selectedChat &&
        String(window.selectedChat.dataset?.conversationId) ===
            String(currentConversationId)
        ? window.selectedChat
        : document.querySelector(
            `.active-chat[data-conversation-id="${currentConversationId}"]`
        );
    if (!selected) return null;

    const datasetFolderId = parseInt(selected.dataset?.folderId, 10);
    if (Number.isInteger(datasetFolderId) && datasetFolderId > 0) {
        return datasetFolderId;
    }
    const container = selected.closest?.('.folder-chats-container');
    const containerFolderId = parseInt(
        container?.id?.replace('folder-chats-', ''),
        10
    );
    return Number.isInteger(containerFolderId) && containerFolderId > 0
        ? containerFolderId
        : null;
}

window.getActiveConversationFolderId = getActiveConversationFolderId;

// Per-folder cursor pagination state: { lastActivity: string|null, lastId: number|null, allLoaded: boolean, loading: boolean }
const folderPaginationState = new Map();
const FOLDER_CHATS_PAGE_SIZE = 5;

// Folder-level pagination (client-side, all folders loaded but rendered in batches)
const FOLDERS_INITIAL_LIMIT = 10;
const FOLDERS_LOAD_MORE_SIZE = 25;
let foldersDisplayedCount = 0;

// Initialize folders functionality
async function initializeFolders() {
    await loadChatFolders();
    setupFoldersEventListeners();
    setupDragAndDrop();
}

// Setup event listeners for folders
function setupFoldersEventListeners() {
    const expandButton = document.getElementById('expand-folders-btn');
    expandButton?.addEventListener('click', () => {
        const list = expandButton.closest('.list-group');
        const expanded = list.classList.toggle('folders-expanded');
        const label = AurvekI18n.t(expanded ? 'chat_ui.folder.restore' : 'chat_ui.folder.expand');
        expandButton.title = label;
        expandButton.setAttribute('aria-label', label);
        expandButton.setAttribute('aria-pressed', String(expanded));
        expandButton.querySelector('i').className = expanded ? 'fas fa-compress' : 'fas fa-expand';
        expandButton.scrollIntoView({ block: 'nearest' });
    });

    // Add folder button
    document.getElementById('add-folder-header-btn')?.addEventListener('click', showAddFolderModal);
    
    // Save folder button
    document.getElementById('saveFolderBtn')?.addEventListener('click', saveFolderHandler);
    
    // Color presets
    document.querySelectorAll('.color-preset').forEach(preset => {
        preset.addEventListener('click', (e) => {
            const color = e.target.dataset.color;
            document.getElementById('folderColor').value = color;
        });
    });
    
    // Remove from folder button
    document.getElementById('removeFromFolderBtn')?.addEventListener('click', removeFromFolderHandler);
}

// Show add folder modal
function showAddFolderModal() {
    currentEditingFolderId = null;
    document.getElementById('folderModalLabel').textContent = folderText('add');
    document.getElementById('folderName').value = '';
    document.getElementById('folderColor').value = '#3B82F6';
    
    const modal = new bootstrap.Modal(document.getElementById('folderModal'));
    modal.show();
}

// Show edit folder modal
function showEditFolderModal(folderId) {
    const folder = chatFolders.find(f => f.id === folderId);
    if (!folder) return;
    
    currentEditingFolderId = folderId;
    document.getElementById('folderModalLabel').textContent = folderText('edit');
    document.getElementById('folderName').value = folder.name;
    document.getElementById('folderColor').value = folder.color;
    
    const modal = new bootstrap.Modal(document.getElementById('folderModal'));
    modal.show();
}

// Save folder handler
const saveFolderHandler = withSession(async function() {
    const name = document.getElementById('folderName').value.trim();
    const color = document.getElementById('folderColor').value;
    
    if (!name) {
        NotificationModal.toast(folderText('name_required'), 'error');
        return;
    }
    
    try {
        let response;
        if (currentEditingFolderId) {
            // Edit existing folder
            response = await secureFetch(`/api/chat-folders/${currentEditingFolderId}`, {
                method: 'PUT',
                headers: {
                    'Content-Type': 'application/json',
                },
                body: JSON.stringify({ name, color })
            });
        } else {
            // Create new folder
            response = await secureFetch('/api/chat-folders', {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                },
                body: JSON.stringify({ name, color })
            });
        }
        
        const result = await response.json();
        
        if (response.ok) {
            NotificationModal.toast(result.message || folderText('saved'), 'success');
            await reloadFoldersPreservingState();

            // Update existing chat menus
            updateAllChatMenus();
            
            // Close modal
            const modal = bootstrap.Modal.getInstance(document.getElementById('folderModal'));
            modal.hide();
        } else {
            NotificationModal.toast(result.error || folderText('save_failed'), 'error');
        }
    } catch (error) {
        console.error('Error saving folder:', error);
        NotificationModal.toast(folderText('save_failed'), 'error');
    }
});

// Load chat folders
async function loadChatFolders() {
    try {
        // Use embedded data if available (avoids HTTP request on initial load)
        if (typeof embeddedChatFolders !== 'undefined' && embeddedChatFolders !== null) {
            chatFolders = embeddedChatFolders;
            embeddedChatFolders = null; // Clear to avoid reuse on subsequent calls
            renderChatFolders();
            return true;
        }

        // Fallback to API fetch
        const response = await fetch('/api/chat-folders');
        const result = await response.json();

        if (response.ok) {
            chatFolders = result.folders || [];
            renderChatFolders();
            return true;
        } else {
            console.error('Failed to load folders:', result.error);
            return false;
        }
    } catch (error) {
        console.error('Error loading folders:', error);
        return false;
    }
}

// Render chat folders in sidebar (paginated: shows first batch, "Load more" for rest)
function renderChatFolders() {
    const container = document.getElementById('chat-folders-container');
    if (!container) return;

    container.innerHTML = '';
    folderPaginationState.clear();
    if (currentSelectedFolderId && !chatFolders.some(folder => folder.id === currentSelectedFolderId)) {
        currentSelectedFolderId = null;
        updateNewChatButtonState();
    }
    const visibleCount = Math.max(foldersDisplayedCount, FOLDERS_INITIAL_LIMIT);
    const initialBatch = chatFolders.slice(0, visibleCount);
    initialBatch.forEach(folder => {
        container.appendChild(createFolderElement(folder));
    });
    foldersDisplayedCount = initialBatch.length;

    if (chatFolders.length > foldersDisplayedCount) {
        appendFoldersLoadMoreButton(container);
    }
}

// Append "Load more" button for folders list
function appendFoldersLoadMoreButton(container) {
    const remaining = chatFolders.length - foldersDisplayedCount;
    const loadMoreBtn = document.createElement('button');
    loadMoreBtn.className = 'folders-load-more-btn';
    loadMoreBtn.textContent = folderText('load_more_count', {count: remaining});
    loadMoreBtn.onclick = loadMoreFolders;
    container.appendChild(loadMoreBtn);
}

// Load next batch of folders
function loadMoreFolders() {
    const container = document.getElementById('chat-folders-container');
    if (!container) return;

    // Remove existing "Load more" button
    const existingBtn = container.querySelector('.folders-load-more-btn');
    if (existingBtn) existingBtn.remove();

    const nextBatch = chatFolders.slice(foldersDisplayedCount, foldersDisplayedCount + FOLDERS_LOAD_MORE_SIZE);
    nextBatch.forEach(folder => {
        container.appendChild(createFolderElement(folder));
    });
    setupDropZones(container);
    foldersDisplayedCount += nextBatch.length;

    if (foldersDisplayedCount < chatFolders.length) {
        appendFoldersLoadMoreButton(container);
    }
}

// Create folder element
function createFolderElement(folder) {
    const folderDiv = document.createElement('div');
    folderDiv.className = 'folder-item d-flex justify-content-between align-items-center p-2 rounded';
    folderDiv.style.cursor = 'pointer';
    folderDiv.dataset.folderId = folder.id;
    folderDiv.dataset.folderExpanded = 'false';
    folderDiv.dataset.i18nLabel = folderText('drop_here');
    
    // Folder content (left side)
    const folderContent = document.createElement('div');
    folderContent.className = 'd-flex align-items-center flex-grow-1';
    folderContent.draggable = !admin_view && chatFolders.length > 1;
    
    // Get folder icon based on state
    const iconClass = folderDiv.dataset.folderExpanded === 'true' ? 'fa-folder-open' : 'fa-folder';

    // Chat count for tooltip
    const chatCount = folder.conversation_count || 0;
    const chatCountText = folderText('chat_count', {count: chatCount});

    const chevron = document.createElement('i');
    chevron.className = 'fas fa-chevron-right folder-chevron';
    const icon = document.createElement('i');
    icon.className = `fas ${iconClass} folder-icon me-2`;
    icon.style.color = folder.color;
    icon.style.fontSize = '16px';
    const folderName = document.createElement('span');
    folderName.className = 'folder-name';
    folderName.textContent = folder.name;
    folderContent.append(chevron, icon, folderName);

    // Set tooltip with chat count
    folderDiv.title = chatCountText;
    if (folderContent.draggable) folderContent.title = chatCountText + ' · ' + folderText('drag');
    
    // Actions dropdown (right side) - now hidden by default, shown on hover
    const actionsDiv = document.createElement('div');
    actionsDiv.className = 'folder-actions dropdown';
    actionsDiv.innerHTML = `
        <button class="btn btn-sm btn-ghost dropdown-toggle" type="button" data-bs-toggle="dropdown"
                data-bs-config='{"popperConfig":{"strategy":"fixed"}}' aria-expanded="false">
            <i class="fas fa-ellipsis-h"></i>
        </button>
        <ul class="dropdown-menu dropdown-menu-end dropdown-menu-dark folder-dropdown-menu">
            <li><button type="button" class="dropdown-item" data-move="-1">
                <i class="fas fa-arrow-up"></i> ${folderText('move_up')}
            </button></li>
            <li><button type="button" class="dropdown-item" data-move="1">
                <i class="fas fa-arrow-down"></i> ${folderText('move_down')}
            </button></li>
            <li><a class="dropdown-item" href="#" onclick="showEditFolderModal(${folder.id})">
                <i class="fas fa-edit"></i> ${folderText('edit')}
            </a></li>
            <li><a class="dropdown-item text-danger" href="#" onclick="deleteFolderHandler(${folder.id})">
                <i class="fas fa-trash"></i> ${folderText('delete')}
            </a></li>
        </ul>
    `;

    actionsDiv.querySelector('button').setAttribute('aria-label', folder.name);
    actionsDiv.querySelectorAll('[data-move]').forEach(button => {
        const step = Number(button.dataset.move);
        button.addEventListener('click', () => moveFolder(folder, chatFolders.indexOf(folder) + step));
        actionsDiv.addEventListener('show.bs.dropdown', () => {
            button.disabled = !folderContent.draggable || savingFolderOrder || !chatFolders[chatFolders.indexOf(folder) + step];
        });
    });

    // Click handler for folder (expand/collapse chats in folder)
    folderContent.addEventListener('click', () => toggleFolderChats(folder.id));
    
    folderDiv.appendChild(folderContent);
    folderDiv.appendChild(actionsDiv);
    
    // Add container for folder's chats (initially hidden)
    const folderChatsContainer = document.createElement('div');
    folderChatsContainer.className = 'folder-chats-container mt-2';
    folderChatsContainer.id = `folder-chats-${folder.id}`;
    folderChatsContainer.style.display = 'none';
    
    const folderWrapper = document.createElement('div');
    folderWrapper.className = 'folder-wrapper pb-1';
    folderWrapper.appendChild(folderDiv);
    folderWrapper.appendChild(folderChatsContainer);
    
    if (folderContent.draggable) enableFolderReordering(folder, folderContent, folderWrapper);
    return folderWrapper;
}

// Drag only the folder heading. Chats inside the wrapper keep their own drag behavior.
let draggedFolder = null;
let savingFolderOrder = false;

function enableFolderReordering(folder, heading, wrapper) {
    heading.addEventListener('dragstart', event => {
        if (savingFolderOrder) {
            event.preventDefault();
            return;
        }
        draggedFolder = folder;
        event.dataTransfer.effectAllowed = 'move';
        event.dataTransfer.setData('application/x-aurvek-folder', String(folder.id));
        wrapper.classList.add('folder-dragging');
    });
    heading.addEventListener('dragend', () => {
        draggedFolder = null;
        wrapper.classList.remove('folder-dragging');
        document.querySelector('[data-folder-drop]')?.removeAttribute('data-folder-drop');
    });
    wrapper.addEventListener('dragover', event => {
        if (!draggedFolder || draggedFolder === folder) return;
        event.preventDefault();
        event.dataTransfer.dropEffect = 'move';
        const rect = heading.parentElement.getBoundingClientRect();
        const midpoint = rect.top + rect.height / 2;
        const before = Math.abs(event.clientY - midpoint) < 4
            ? chatFolders.indexOf(draggedFolder) > chatFolders.indexOf(folder)
            : event.clientY < midpoint;
        wrapper.dataset.folderDrop = before ? 'before' : 'after';
    });
    wrapper.addEventListener('dragleave', event => {
        if (!wrapper.contains(event.relatedTarget)) delete wrapper.dataset.folderDrop;
    });
    wrapper.addEventListener('drop', event => {
        if (!draggedFolder || !wrapper.dataset.folderDrop) return;
        event.preventDefault();
        let index = chatFolders.indexOf(folder);
        if (wrapper.dataset.folderDrop === 'after') index++;
        if (chatFolders.indexOf(draggedFolder) < index) index--;
        delete wrapper.dataset.folderDrop;
        moveFolder(draggedFolder, index);
    });
}

async function moveFolder(folder, to) {
    const from = chatFolders.indexOf(folder);
    if (savingFolderOrder || from < 0 || from === to || !chatFolders[to]) return;
    if (to >= foldersDisplayedCount) loadMoreFolders();

    // Move the existing subtree so expanded chats, pagination and selection survive.
    const container = document.getElementById('chat-folders-container');
    const wrapper = container.children[from];
    const previous = chatFolders;
    const next = previous.slice();
    next.splice(from, 1);
    next.splice(to, 0, folder);
    chatFolders = next;
    savingFolderOrder = true;
    container.setAttribute('aria-busy', 'true');
    const anchor = wrapper.nextSibling;
    const target = container.children[to];
    container.insertBefore(wrapper, to > from ? target.nextSibling : target);
    wrapper.firstElementChild.scrollIntoView({ block: 'nearest' });

    try {
        const response = await secureFetch('/api/chat-folders/order', {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ folder_ids: next.map(item => item.id) })
        });
        if (!response?.ok) {
            if (response?.status === 409) await reloadFoldersPreservingState();
            throw new Error('Could not save folder order');
        }
    } catch (error) {
        if (chatFolders === next) {
            chatFolders = previous;
            container.insertBefore(wrapper, anchor);
        }
        if (error.code !== 'session_expired') NotificationModal.toast(folderText('order_failed'), 'error');
    } finally {
        savingFolderOrder = false;
        container.removeAttribute('aria-busy');
    }
}

// Toggle folder chats visibility
function toggleFolderChats(folderId) {
    const container = document.getElementById(`folder-chats-${folderId}`);
    const folderItem = document.querySelector(`[data-folder-id="${folderId}"]`);
    if (!container || !folderItem) return;
    
    // Update selected folder tracking
    const wasExpanded = container.style.display !== 'none';
    
    // Collapse all other folders first and clear their pagination state
    document.querySelectorAll('.folder-chats-container').forEach(folderContainer => {
        folderContainer.style.display = 'none';
        const collapsedFolderId = folderContainer.id.replace('folder-chats-', '');
        if (collapsedFolderId) folderPaginationState.delete(Number(collapsedFolderId));
    });

    // Remove active styling from all folders and update icons
    document.querySelectorAll('.folder-item').forEach(item => {
        item.classList.remove('folder-selected');
        item.dataset.folderExpanded = 'false';
        const icon = item.querySelector('.folder-icon');
        if (icon) {
            icon.classList.remove('fa-folder-open');
            icon.classList.add('fa-folder');
        }
    });
    
    if (wasExpanded) {
        // If this folder was expanded, collapse it and deselect
        container.style.display = 'none';
        currentSelectedFolderId = null;
        folderPaginationState.delete(folderId);
        folderItem.dataset.folderExpanded = 'false';
        const icon = folderItem.querySelector('.folder-icon');
        if (icon) {
            icon.classList.remove('fa-folder-open');
            icon.classList.add('fa-folder');
        }
        updateNewChatButtonState();
    } else {
        // Expand this folder and select it
        container.style.display = 'block';
        currentSelectedFolderId = folderId;
        
        // Add active styling to selected folder and update icon
        folderItem.classList.add('folder-selected');
        folderItem.dataset.folderExpanded = 'true';
        const icon = folderItem.querySelector('.folder-icon');
        if (icon) {
            icon.classList.remove('fa-folder');
            icon.classList.add('fa-folder-open');
        }
        
        loadFolderChats(folderId, () => {
            if (currentSelectedFolderId === folderId) {
                container.parentElement.scrollIntoView({ block: 'nearest' });
            }
        });
        updateNewChatButtonState();
    }
}

// Update conversation count for a specific folder without reloading everything
async function updateFolderConversationCount(folderId) {
    try {
        const response = await secureFetch(`/api/conversations?user_id=${user_id}&folder_id=${folderId}&limit=50`);
        if (!response) {
            // secureFetch returned null (session expired, modal already shown)
            return;
        }
        const folderConversations = await response.json();
        
        // Find the folder element and update its count
        const folderElement = document.querySelector(`[data-folder-id="${folderId}"]`);
        if (folderElement) {
            const countElement = folderElement.querySelector('.conversation-count');
            if (countElement) {
                countElement.textContent = `(${folderConversations.length})`;
            }
        }
    } catch (error) {
        if (error.code === 'session_expired') {
            // Session validation was already handled by secureFetch, no need to log as error
        } else {
            console.error('Error updating folder conversation count:', error);
        }
    }
}

// Load chats for a specific folder with cursor pagination (sorted by last_activity)
async function loadFolderChats(folderId, onComplete = null, cursorParams = null) {
    const container = document.getElementById(`folder-chats-${folderId}`);
    if (!container) return;

    // In-flight guard via pagination state
    let state = folderPaginationState.get(folderId);
    if (state && state.loading) return;

    const isFirstPage = (cursorParams === null);

    if (isFirstPage) {
        // Reset state and clear container for fresh load
        state = { lastActivity: null, lastId: null, allLoaded: false, loading: true };
        folderPaginationState.set(folderId, state);
        container.innerHTML = '';
    } else {
        if (!state) return;
        state.loading = true;
        // Remove existing "Load more" button before fetching next page
        const existingBtn = container.querySelector('.folder-load-more-btn');
        if (existingBtn) existingBtn.remove();
    }

    try {
        let url = `/api/conversations?user_id=${user_id}&folder_id=${folderId}&limit=${FOLDER_CHATS_PAGE_SIZE}`;
        if (cursorParams) {
            if (cursorParams.beforeActivity) url += `&before_activity=${encodeURIComponent(cursorParams.beforeActivity)}`;
            if (cursorParams.beforeId) url += `&before_id=${cursorParams.beforeId}`;
        }

        const response = await secureFetch(url);
        if (!response) return; // secureFetch returned null (session expired)

        const conversations = await response.json();

        if (isFirstPage && conversations.length === 0) {
            const emptyMsg = document.createElement('div');
            emptyMsg.className = 'folder-empty-msg';
            emptyMsg.textContent = folderText('empty');
            container.appendChild(emptyMsg);
        } else {
            conversations.forEach(conversation => {
                const chatElement = createFolderChatElement(conversation, folderId);
                container.appendChild(chatElement);
            });

            // Update compound cursor from the last (oldest) conversation in the batch
            if (conversations.length > 0) {
                const lastConv = conversations[conversations.length - 1];
                state.lastActivity = lastConv.last_activity || null;
                state.lastId = Number(lastConv.id);
            }

            // Determine if all items have been loaded
            if (conversations.length < FOLDER_CHATS_PAGE_SIZE) {
                state.allLoaded = true;
            } else {
                // Append "Load more" button
                const loadMoreBtn = document.createElement('button');
                loadMoreBtn.className = 'folder-load-more-btn';
                loadMoreBtn.textContent = folderText('load_more');
                loadMoreBtn.onclick = () => loadMoreFolderChats(folderId);
                container.appendChild(loadMoreBtn);
            }
        }

        // Execute callback if provided (after DOM is updated)
        if (onComplete && typeof onComplete === 'function') {
            onComplete();
        }
    } catch (error) {
        if (error.code === 'session_expired') {
            // Already handled by secureFetch
        } else {
            console.error('Error loading folder chats:', error);
        }
    } finally {
        if (state) state.loading = false;
    }
}

// Load next page of chats for a folder
function loadMoreFolderChats(folderId) {
    const state = folderPaginationState.get(folderId);
    if (!state || state.allLoaded || state.loading) return;
    loadFolderChats(folderId, null, { beforeActivity: state.lastActivity, beforeId: state.lastId });
}

// Create chat element for folder
function createFolderChatElement(conversation, folderId = null) {
    const chatElement = document.createElement('a');
    chatElement.href = '#';
    chatElement.className = 'list-group-item list-group-item-action folder-chat-item';
    chatElement.dataset.conversationId = conversation.id;
    chatElement.dataset.lastActivity = conversation.last_activity || '';
    chatElement.dataset.machine = conversation.machine || '';
    chatElement.dataset.llmModel = conversation.llm_model || '';
    chatElement.dataset.externalChannels = typeof getConversationExternalChannels === 'function'
        ? getConversationExternalChannels(conversation).join(' ')
        : '';
    if (Number.isInteger(Number(folderId)) && Number(folderId) > 0) {
        chatElement.dataset.folderId = String(folderId);
    }
    if (conversation.llm_id) {
        chatElement.dataset.llmId = String(conversation.llm_id);
    }
    if (conversation.prompt_id) {
        chatElement.dataset.promptId = String(conversation.prompt_id);
    }
    chatElement._conversationData = conversation;

    const chatName = conversation.chat_name || `Chat ${conversation.id}`;
    
    // Create the chat content
    const chatContent = document.createElement('div');
    chatContent.className = 'chat-content-container d-flex justify-content-between align-items-center';
    
    const chatInfo = document.createElement('div');
    chatInfo.className = 'chat-content';
    const chatNameElement = document.createElement('div');
    chatNameElement.className = 'chat-name';
    if (typeof renderConversationName === 'function') {
        renderConversationName(chatNameElement, conversation, chatName);
    } else {
        chatNameElement.textContent = chatName;
    }
    const chatDate = document.createElement('small');
    chatDate.className = 'text-muted';
    chatDate.textContent = new Date(conversation.start_date).toLocaleDateString();
    chatInfo.appendChild(chatNameElement);
    chatInfo.appendChild(chatDate);
    
    // Create the complete chat menu (same as main chats)
    const chatMenu = createChatMenuForFolder(conversation);
    const externalDeviceBadge = typeof createExternalDeviceBadge === 'function'
        ? createExternalDeviceBadge(conversation)
        : null;
    chatContent.appendChild(chatInfo);
    if (externalDeviceBadge) {
        chatElement.classList.add('external-device-row');
        chatContent.appendChild(externalDeviceBadge);
    }
    chatContent.appendChild(chatMenu);
    chatElement.appendChild(chatContent);

    // Make folder chat items draggable (to move out of folder or between folders)
    chatElement.setAttribute('draggable', 'true');
    chatElement.style.cursor = 'grab';
    chatElement.addEventListener('dragstart', handleDragStart);
    chatElement.addEventListener('dragend', handleDragEnd);

    // Click handler to continue conversation
    chatElement.addEventListener('click', (e) => {
        if (!e.target.closest('.chat-menu') && !e.target.closest('.external-device-badge')) {
            // Remove active-chat class from ALL chats everywhere
            document.querySelectorAll('.active-chat').forEach(el => {
                el.classList.remove('active-chat');
            });
            
            // Add active-chat class to this element
            chatElement.classList.add('active-chat');
            
            // Update selectedChat global variable so active chat detection works
            window.selectedChat = chatElement;
            
            continueConversation(
                conversation.id,
                chatName,
                conversation.machine,
                false,
                null,
                conversation
            );
        }
    });
    
    return chatElement;
}

// Create chat menu for folder chats (similar to main chat menu)
function createChatMenuForFolder(conversation) {
    const chatMenu = document.createElement('div');
    chatMenu.classList.add('chat-menu');

    const ellipsisIcon = document.createElement('i');
    ellipsisIcon.classList.add('fas', 'fa-ellipsis-h');
    chatMenu.appendChild(ellipsisIcon);

    const chatMenuContent = document.createElement('div');
    chatMenuContent.classList.add('chat-menu-content');
    chatMenu.appendChild(chatMenuContent);

    // Rename option
    const renameLink = createMenuLink('fa-edit', folderText('rename'), () => renameConversation(conversation.id));
    chatMenuContent.appendChild(renameLink);

    // Download MP3 option
    const downloadAudioLink = createMenuLink('fa-music', folderText('download_mp3'), () => downloadAudio(conversation.id));
    chatMenuContent.appendChild(downloadAudioLink);

    // Download PDF option
    const downloadPdfLink = createMenuLink('fa-download', folderText('download_pdf'), () => downloadPDF(conversation.id));
    chatMenuContent.appendChild(downloadPdfLink);

    // Delete option
    const deleteLink = createMenuLink('fa-trash-alt', folderText('delete'), () => deleteConversation(conversation.id), 'text-danger');
    chatMenuContent.appendChild(deleteLink);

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
        typeof isConversationIncognitoData === 'function' &&
        !isConversationIncognitoData(conversation) &&
        typeof createPhoneCallsMenuLink === 'function' &&
        typeof conversationUsesPlatform === 'function' &&
        (!conversation.locked || conversationUsesPlatform(conversation, 'phone'))) {
        chatMenuContent.appendChild(createPhoneCallsMenuLink(conversation));
    }

    if (typeof conversationHasMessagingChannel !== 'function' ||
        !conversationHasMessagingChannel(conversation)) {
        const externalAccessLink = createMenuLink('fa-plug', folderText('external_access'), () => openExternalAccessModal(conversation.id));
        chatMenuContent.appendChild(externalAccessLink);
    }

    // Add folder options section
    addFolderOptionsToMenu(chatMenuContent, conversation.id, true);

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

    // Close menu when clicking a menu item
    chatMenuContent.addEventListener('click', (e) => {
        if (e.target.closest('a')) {
            closeAllChatMenus();
        }
        e.stopPropagation();
    });

    return chatMenu;
}

// Delete folder handler
const deleteFolderHandler = withSession(function(folderId) {
    const folder = chatFolders.find(f => f.id === folderId);
    if (!folder) return;

    const confirmMessage = folderText('delete_confirm', {name: folder.name});

    NotificationModal.confirm(folderText('delete_title'), confirmMessage, async () => {
        try {
            const response = await secureFetch(`/api/chat-folders/${folderId}`, {
                method: 'DELETE'
            });

            const result = await response.json();

            if (response.ok) {
                NotificationModal.toast(result.message || folderText('deleted'), 'success');
                await reloadFoldersPreservingState();
                loadConversations(false, false);
            } else {
                NotificationModal.toast(result.error || folderText('delete_failed'), 'error');
            }
        } catch (error) {
            console.error('Error deleting folder:', error);
            NotificationModal.toast(folderText('delete_failed'), 'error');
        }
    }, null, { type: 'error', confirmText: folderText('delete') });
});

// Show move chat modal
function showMoveChatModal(conversationId) {
    currentMovingConversationId = conversationId;
    
    // Populate folders list
    const foldersList = document.getElementById('foldersList');
    if (!foldersList) return;
    
    foldersList.innerHTML = '';
    
    chatFolders.forEach(folder => {
        const folderOption = document.createElement('button');
        folderOption.className = 'list-group-item list-group-item-action d-flex align-items-center';
        folderOption.innerHTML = `
            <div class="folder-color-indicator me-2" style="background-color: ${folder.color}; width: 12px; height: 12px; border-radius: 50%;"></div>
            <span>${escapeHTML(folder.name)}</span>
        `;
        
        folderOption.addEventListener('click', () => moveChatToFolder(conversationId, folder.id));
        foldersList.appendChild(folderOption);
    });
    
    const modal = new bootstrap.Modal(document.getElementById('moveChatModal'));
    modal.show();
}

// Move chat to folder
const moveChatToFolder = withSession(async function(conversationId, folderId) {
    try {
        const response = await secureFetch(`/api/conversations/${conversationId}/move-to-folder`, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
            },
            body: JSON.stringify({ folder_id: folderId })
        });
        
        const result = await response.json();
        
        if (response.ok) {
            NotificationModal.toast(result.message || folderText('chat_moved'), 'success');

            // Close modal
            const modal = bootstrap.Modal.getInstance(document.getElementById('moveChatModal'));
            modal.hide();

            if (folderId) {
                // Moving INTO a folder: remove from main sidebar list
                removeConversationElement(conversationId);
                if (typeof loadedConversationIds !== 'undefined') {
                    loadedConversationIds.delete(conversationId);
                }

                // If the active conversation was moved, open folder and highlight it
                if (Number(conversationId) === Number(currentConversationId)) {
                    await openFolderAndHighlight(folderId, conversationId);
                } else {
                    await reloadFoldersPreservingState();
                }
            } else {
                // Removing FROM a folder: refresh folders and reload main conversation list
                await reloadFoldersPreservingState();
                allConversationsLoaded = false;
                oldestLoadedActivity = null;
                oldestLoadedId = null;
                document.getElementById('dynamic-chats-container').innerHTML = '';
                loadedConversationIds.clear();
                loadConversations(false, true);
            }
        } else {
            NotificationModal.toast(result.error || folderText('move_failed'), 'error');
        }
    } catch (error) {
        console.error('Error moving chat:', error);
        NotificationModal.toast(folderText('move_failed'), 'error');
    }
});

// Open a folder and highlight a specific conversation inside it
async function openFolderAndHighlight(folderId, conversationId) {
    // Wait for folder section DOM to be rebuilt
    await loadChatFolders();

    // Collapse all folders first
    document.querySelectorAll('.folder-chats-container').forEach(fc => {
        fc.style.display = 'none';
        const id = fc.id.replace('folder-chats-', '');
        if (id) folderPaginationState.delete(Number(id));
    });
    document.querySelectorAll('.folder-item').forEach(item => {
        item.classList.remove('folder-selected');
        item.dataset.folderExpanded = 'false';
        const icon = item.querySelector('.folder-icon');
        if (icon) {
            icon.classList.remove('fa-folder-open');
            icon.classList.add('fa-folder');
        }
    });

    // Expand the target folder
    const container = document.getElementById(`folder-chats-${folderId}`);
    const folderItem = document.querySelector(`[data-folder-id="${folderId}"]`);
    if (!container || !folderItem) return;

    container.style.display = 'block';
    currentSelectedFolderId = folderId;
    folderItem.classList.add('folder-selected');
    folderItem.dataset.folderExpanded = 'true';
    const icon = folderItem.querySelector('.folder-icon');
    if (icon) {
        icon.classList.remove('fa-folder');
        icon.classList.add('fa-folder-open');
    }

    // Load folder chats and highlight the moved conversation via onComplete callback
    await loadFolderChats(folderId, () => {
        const chatEl = container.querySelector(`[data-conversation-id="${conversationId}"]`);
        if (chatEl && Number(conversationId) === Number(currentConversationId)) {
            chatEl.classList.add('active-chat');
        }
    });

    updateNewChatButtonState();
}

// Reload folders while preserving the currently expanded folder
async function reloadFoldersPreservingState() {
    if (await loadChatFolders() && currentSelectedFolderId) {
        toggleFolderChats(currentSelectedFolderId);
    }
}

// Remove from folder handler
function removeFromFolderHandler() {
    if (!currentMovingConversationId) return;
    moveChatToFolder(currentMovingConversationId, null);
}

// Setup drag and drop functionality
function setupDragAndDrop() {
    // Make chat items draggable
    makeChatItemsDraggable();
    
    // Make folders drop targets
    makeFoldersDroppable();
}

// Make chat items draggable
function makeChatItemsDraggable() {
    // Function to add drag attributes to existing chat items
    const addDragToChats = () => {
        const chatItems = document.querySelectorAll('#sidebar .list-group-item[data-conversation-id]:not(.folder-chat-item)');
        chatItems.forEach(chatItem => {
            if (!chatItem.hasAttribute('draggable')) {
                chatItem.setAttribute('draggable', 'true');
                chatItem.addEventListener('dragstart', handleDragStart);
                chatItem.addEventListener('dragend', handleDragEnd);
                
                // Set draggable cursor but don't add visual drag handle
                chatItem.style.cursor = 'grab';
            }
        });
        
        // Enhance existing chat menus with folder options
        chatItems.forEach(chatItem => {
            if (!chatItem.hasAttribute('data-folder-menu-enhanced')) {
                chatItem.setAttribute('data-folder-menu-enhanced', 'true');
                enhanceExistingChatMenu(chatItem);
            }
        });
    };
    
    // Initial setup
    addDragToChats();
    
    // Setup observer for new chat items
    const observer = new MutationObserver((mutations) => {
        let shouldUpdate = false;
        mutations.forEach(mutation => {
            if (mutation.type === 'childList' && mutation.addedNodes.length > 0) {
                shouldUpdate = true;
            }
        });
        
        if (shouldUpdate) {
            // Wait a bit for the original menu to be created
            setTimeout(() => {
                addDragToChats();
            }, 200);
        }
    });
    
    const chatContainer = document.getElementById('dynamic-chats-container');
    if (chatContainer) {
        observer.observe(chatContainer, { childList: true, subtree: true });
    }
}

function setupDropZones(root = document) {
    const folderItems = root.querySelectorAll('.folder-item');
    folderItems.forEach(folderItem => {
        if (folderItem.hasAttribute('data-drop-zone-ready')) return;
        folderItem.setAttribute('data-drop-zone-ready', 'true');
        folderItem.addEventListener('dragover', handleDragOver);
        folderItem.addEventListener('drop', handleDrop);
        folderItem.addEventListener('dragenter', handleDragEnter);
        folderItem.addEventListener('dragleave', handleDragLeave);
    });

    // Make expanded folder chat lists also drop targets (drop onto the open chat list)
    const folderChatsContainers = root.querySelectorAll('.folder-chats-container');
    folderChatsContainers.forEach(container => {
        if (container.hasAttribute('data-drop-zone-ready')) return;
        container.setAttribute('data-drop-zone-ready', 'true');
        const folderId = parseInt(container.id.replace('folder-chats-', ''));
        container.addEventListener('dragover', handleDragOver);
        container.addEventListener('drop', (e) => handleDrop(e, folderId));
        container.addEventListener('dragenter', (e) => {
            if (draggedConversationId) {
                e.preventDefault();
                // Highlight the parent folder item
                const folderItem = document.querySelector(`[data-folder-id="${folderId}"]`);
                if (folderItem) folderItem.classList.add('drag-over');
            }
        });
        container.addEventListener('dragleave', (e) => {
            if (!container.contains(e.relatedTarget)) {
                const folderItem = document.querySelector(`[data-folder-id="${folderId}"]`);
                if (folderItem) folderItem.classList.remove('drag-over');
            }
        });
    });

    // Make the main chats container a drop zone (to remove from folders)
    const mainChatsContainer = document.getElementById('dynamic-chats-container');
    if (mainChatsContainer && !mainChatsContainer.hasAttribute('data-drop-zone-ready')) {
        mainChatsContainer.setAttribute('data-drop-zone-ready', 'true');
        mainChatsContainer.dataset.i18nLabel = folderText('drop_main');
        mainChatsContainer.addEventListener('dragover', handleDragOver);
        mainChatsContainer.addEventListener('drop', (e) => handleDrop(e, null));
        mainChatsContainer.addEventListener('dragenter', (e) => {
            if (draggedConversationId) {
                e.preventDefault();
                mainChatsContainer.classList.add('drag-over');
            }
        });
        mainChatsContainer.addEventListener('dragleave', (e) => {
            if (!mainChatsContainer.contains(e.relatedTarget)) {
                mainChatsContainer.classList.remove('drag-over');
            }
        });
    }

    // Also the load-more button area as drop target
    const loadMoreBtn = document.getElementById('load-more-button');
    if (loadMoreBtn && !loadMoreBtn.hasAttribute('data-drop-zone-ready')) {
        loadMoreBtn.setAttribute('data-drop-zone-ready', 'true');
        loadMoreBtn.addEventListener('dragover', handleDragOver);
        loadMoreBtn.addEventListener('drop', (e) => handleDrop(e, null));
    }
}

// Make folders drop targets
function makeFoldersDroppable() {
    // Setup initially and after folder updates
    setupDropZones();
    
    // Re-setup when folders are updated
    const originalRenderChatFolders = renderChatFolders;
    renderChatFolders = function() {
        originalRenderChatFolders.call(this);
        setupDropZones();
    };
}

// Drag and drop event handlers
let draggedConversationId = null;

function handleDragStart(e) {
    draggedConversationId = e.target.dataset.conversationId;
    e.target.style.opacity = '0.5';
    e.target.style.cursor = 'grabbing';
    
    // Show drop zones
    document.querySelectorAll('.folder-item').forEach(folder => {
        folder.classList.add('drop-zone-active');
    });
    
    e.dataTransfer.effectAllowed = 'move';
    e.dataTransfer.setData('text/html', e.target.outerHTML);
}

function handleDragEnd(e) {
    e.target.style.opacity = '';
    e.target.style.cursor = 'grab';
    draggedConversationId = null;
    
    // Hide drop zones
    document.querySelectorAll('.folder-item').forEach(folder => {
        folder.classList.remove('drop-zone-active', 'drag-over');
    });
    
    // Remove drag-over highlight from main chats container
    const mainChatsContainer = document.getElementById('dynamic-chats-container');
    if (mainChatsContainer) mainChatsContainer.classList.remove('drag-over');
}

function handleDragOver(e) {
    if (draggedConversationId) {
        e.preventDefault();
        e.dataTransfer.dropEffect = 'move';
    }
}

function handleDragEnter(e) {
    if (draggedConversationId) {
        e.preventDefault();
        e.target.closest('.folder-item')?.classList.add('drag-over');
    }
}

function handleDragLeave(e) {
    const folderItem = e.target.closest('.folder-item');
    if (folderItem && !folderItem.contains(e.relatedTarget)) {
        folderItem.classList.remove('drag-over');
    }
}

function handleDrop(e, targetFolderId = null) {
    e.preventDefault();
    
    if (!draggedConversationId) return;
    
    // Get target folder ID if not provided
    if (targetFolderId === null) {
        const folderItem = e.target.closest('.folder-item');
        if (folderItem) {
            targetFolderId = parseInt(folderItem.dataset.folderId);
        }
        // If targetFolderId is still null, it means we're dropping on main area (remove from folder)
    }
    
    // Move the conversation
    moveChatToFolderDragDrop(draggedConversationId, targetFolderId);
    
    // Clean up UI
    document.querySelectorAll('.folder-item').forEach(folder => {
        folder.classList.remove('drag-over');
    });
}

// Move chat to folder via drag and drop
const moveChatToFolderDragDrop = withSession(async function(conversationId, folderId) {
    try {
        const response = await secureFetch(`/api/conversations/${conversationId}/move-to-folder`, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
            },
            body: JSON.stringify({ folder_id: folderId })
        });
        
        const result = await response.json();
        
        if (response.ok) {
            NotificationModal.toast(
                folderText(folderId ? 'moved_to_folder' : 'removed_from_folder'),
                'success'
            );

            if (folderId) {
                // Moving INTO a folder: remove from main sidebar list
                removeConversationElement(conversationId);
                if (typeof loadedConversationIds !== 'undefined') {
                    loadedConversationIds.delete(conversationId);
                }

                // If the active conversation was moved, open folder and highlight it
                if (Number(conversationId) === Number(currentConversationId)) {
                    await openFolderAndHighlight(folderId, conversationId);
                } else {
                    // Non-active conversation: open the target folder to show where it landed
                    await openFolderAndHighlight(folderId, conversationId);
                }
            } else {
                // Removing FROM a folder: refresh folders and reload main conversation list
                await reloadFoldersPreservingState();
                allConversationsLoaded = false;
                oldestLoadedActivity = null;
                oldestLoadedId = null;
                document.getElementById('dynamic-chats-container').innerHTML = '';
                loadedConversationIds.clear();
                loadConversations(false, true);
            }
        } else {
            NotificationModal.toast(result.error || folderText('move_failed'), 'error');
        }
    } catch (error) {
        console.error('Error moving chat:', error);
        NotificationModal.toast(folderText('move_failed'), 'error');
    }
});

// Enhance existing chat menu with folder options
function enhanceExistingChatMenu(chatItem) {
    const conversationId = chatItem.dataset.conversationId;
    if (!conversationId) return;
    
    // Function to add folder options
    const addFolderOptions = () => {
        const chatMenu = chatItem.querySelector('.chat-menu');
        const chatMenuContent = chatMenu?.querySelector('.chat-menu-content');
        
        if (chatMenuContent && !chatMenuContent.querySelector('.folders-menu-section')) {
            // Add folder options to existing menu
            addFolderOptionsToMenu(chatMenuContent, conversationId);
            return true;
        }
        return false;
    };
    
    // Try immediately first
    if (!addFolderOptions()) {
        // Wait for the chat menu to be created by the original script
        setTimeout(() => {
            addFolderOptions();
        }, 100);
    }
}

// Check if a conversation is currently in a folder
function isConversationInFolder(conversationId) {
    // Simple and direct: check if the conversation exists as a folder-chat-item
    const folderChatItem = document.querySelector(`.folder-chat-item[data-conversation-id="${conversationId}"]`);
    const isInFolder = !!folderChatItem;
    
    return isInFolder;
}

// Add folder options to existing chat menu
function addFolderOptionsToMenu(menuContent, conversationId, isInFolderContext = false) {
    // Create folder section
    const folderSection = document.createElement('div');
    folderSection.className = 'folders-menu-section';
    
    // Add separator before folder options
    const separator = document.createElement('div');
    separator.classList.add('menu-separator');
    folderSection.appendChild(separator);
    
    // Add "Move to Folder" submenu
    if (chatFolders.length > 0) {
        const moveToFolderLink = createFolderMenuLink('fa-folder-open', folderText('move_to'), () => {
            showMoveChatModal(conversationId);
        });
        folderSection.appendChild(moveToFolderLink);
    }
    
    // Add "Remove from Folder" option only if chat is in a folder
    const isInFolder = isInFolderContext || isConversationInFolder(conversationId);
    if (isInFolder) {
        const removeFromFolderLink = createFolderMenuLink('fa-times', folderText('remove_from'), () => {
            moveChatToFolderDragDrop(conversationId, null);
        });
        folderSection.appendChild(removeFromFolderLink);
    }
    
    // Try to insert before WhatsApp section, or at the end
    const existingLinks = menuContent.querySelectorAll('.menu-link');
    let insertBeforeElement = null;
    
    // Look for WhatsApp or other platform links
    for (let link of existingLinks) {
        if (link.textContent.toLowerCase().includes('whatsapp') || 
            link.textContent.toLowerCase().includes('telegram')) {
            // Find the separator before this link
            let prevElement = link.previousElementSibling;
            while (prevElement && !prevElement.classList.contains('menu-separator')) {
                prevElement = prevElement.previousElementSibling;
            }
            if (prevElement) {
                insertBeforeElement = prevElement;
                break;
            }
        }
    }
    
    if (insertBeforeElement) {
        menuContent.insertBefore(folderSection, insertBeforeElement);
    } else {
        menuContent.appendChild(folderSection);
    }
}

// Create a menu link similar to the original createMenuLink function
function createFolderMenuLink(iconClass, text, onClick, additionalClass = '') {
    const link = document.createElement('a');
    link.href = '#';
    link.classList.add('menu-link');
    if (additionalClass) {
        link.classList.add(additionalClass);
    }
    
    const icon = document.createElement('i');
    icon.classList.add('fas', iconClass);
    
    const textNode = document.createTextNode(` ${text}`);
    
    link.appendChild(icon);
    link.appendChild(textNode);
    
    link.addEventListener('click', (e) => {
        e.preventDefault();
        e.stopPropagation();
        onClick();
        
        // Close the menu after clicking
        const menuContent = link.closest('.chat-menu-content');
        if (menuContent) {
            menuContent.style.display = 'none';
        }
    });
    
    return link;
}

// Update all existing chat menus with current folder options
function updateAllChatMenus() {
    const chatItems = document.querySelectorAll('#sidebar .list-group-item[data-conversation-id]:not(.folder-chat-item)');
    chatItems.forEach(chatItem => {
        const menuContent = chatItem.querySelector('.chat-menu-content');
        if (menuContent) {
            // Remove existing folder section
            const existingSection = menuContent.querySelector('.folders-menu-section');
            if (existingSection) {
                existingSection.remove();
            }
            
            // Re-add folder options with updated data
            const conversationId = chatItem.dataset.conversationId;
            if (conversationId) {
                addFolderOptionsToMenu(menuContent, conversationId);
            }
        }
    });
}

// Initialize when everything is loaded
if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initializeFoldersDelayed);
} else {
    initializeFoldersDelayed();
}

function initializeFoldersDelayed() {
    // Wait for chat.js to be fully loaded and initialized
    setTimeout(async () => {
        await initializeFolders();
        // Also enhance any existing chat items that might already be loaded
        updateAllChatMenus();
        
        // Setup new chat button integration
        setupNewChatIntegration();
    }, 500);
}

// Update new chat button state based on selected folder
function updateNewChatButtonState() {
    const newChatBtn = document.getElementById('new-chat-main-btn');
    if (!newChatBtn) return;
    
    if (currentSelectedFolderId) {
        // Update button text to show it will create in folder
        const folder = chatFolders.find(f => f.id === currentSelectedFolderId);
        if (folder) {
            const originalText = newChatBtn.getAttribute('data-original-text') || newChatBtn.textContent;
            if (!newChatBtn.getAttribute('data-original-text')) {
                newChatBtn.setAttribute('data-original-text', originalText);
            }
            newChatBtn.textContent = folderText('new_chat_in', {name: folder.name});
            newChatBtn.classList.add('btn-folder-selected');
        }
    } else {
        // Restore original button text
        const originalText = newChatBtn.getAttribute('data-original-text');
        if (originalText) {
            newChatBtn.textContent = originalText;
        }
        newChatBtn.classList.remove('btn-folder-selected');
    }
}

// Setup integration with new chat functionality
function setupNewChatIntegration() {
    if (window.__foldersNewChatIntegrated) return;
    window.__foldersNewChatIntegrated = true;

    // Store reference to original startNewConversation function if it exists
    if (typeof window.startNewConversation === 'function') {
        window.originalStartNewConversation = window.startNewConversation;
    }

    // Store reference to original updateActiveChatName function
    if (typeof window.updateActiveChatName === 'function') {
        window.originalUpdateActiveChatName = window.updateActiveChatName;
    }
    
    // Override updateActiveChatName to also update folder chats
    window.updateActiveChatName = function(newName) {
        // Call original function first
        if (typeof window.originalUpdateActiveChatName === 'function') {
            window.originalUpdateActiveChatName(newName);
        }
        
        // Also update in folder chats if applicable
        const folderChatsContainers = document.querySelectorAll('.folder-chats-container');
        folderChatsContainers.forEach(container => {
            const activeChatElement = container.querySelector('.folder-chat-item.active-chat');
            if (activeChatElement) {
                const chatNameSpan = activeChatElement.querySelector('.chat-name');
                if (chatNameSpan) {
                    chatNameSpan.textContent = newName;
                }
            }
        });
    };
    
    // Override startNewConversation to support folders
    window.startNewConversation = async function(promptId = null, options = {}) {
        const incognito = options && options.incognito === true;
        const forceCreate = options && options.__forceCreate === true;
        const targetFolderId = incognito ? null : currentSelectedFolderId;
        const activeFolderId = getActiveConversationFolderId();
        const reuseLocationMatches = Number(targetFolderId || 0) ===
            Number(activeFolderId || 0);
        const selectedPromptId = parseInt(
            document.getElementById('promptDropdown')?.value,
            10
        );
        const reuseContextMatches = promptId === null &&
            Number.isInteger(selectedPromptId) &&
            selectedPromptId === window.getActiveConversationPromptId?.() &&
            !currentConversationIncognito &&
            !(window.activeConversationHasExternalAccess?.() || false);
        
        // If no folder selected, use original function
        if ((!targetFolderId || incognito) && typeof window.originalStartNewConversation === 'function') {
            return window.originalStartNewConversation(promptId, options);
        }
        
        // Admin check
        if (admin_view) {
            return Promise.resolve();
        }

        if (!forceCreate && reuseLocationMatches && reuseContextMatches &&
            !incognito && !isFirstCall && isCurrentConversationEmpty) {
            if (window.modelSelector?.reconcileDefaultForEmptyConversation &&
                currentConversationId) {
                const reuseConversationId = currentConversationId;
                const reuseViewGeneration = conversationViewGeneration;
                const reused = await window.modelSelector
                    .reconcileDefaultForEmptyConversation(
                        reuseConversationId,
                        reuseViewGeneration
                    );
                if (reused) return true;
                if (!isCurrentConversationView(
                    reuseConversationId,
                    reuseViewGeneration
                )) return false;
                return window.startNewConversation(promptId, {
                    ...options,
                    __forceCreate: true
                });
            }
            return window.startNewConversation(promptId, {
                ...options,
                __forceCreate: true
            });
        }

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
        const llmId = typeof window.getSelectedNewChatLlmId === 'function'
            ? window.getSelectedNewChatLlmId(options)
            : parseInt(document.getElementById('llmDropdown')?.value, 10);
        if (!isNaN(llmId) && llmId > 0) {
            body.llm_id = llmId;
        }
        
        // Add folder_id if a folder is selected
        if (targetFolderId && !incognito) {
            body.folder_id = targetFolderId;
        }
        
        const beforeCreate = typeof maybeCloseCurrentIncognitoBeforeLeaving === 'function'
            ? maybeCloseCurrentIncognitoBeforeLeaving()
            : Promise.resolve(true);

        let data;
        try {
            const canContinue = await beforeCreate;
            if (!canContinue) return;

            const response = await secureFetch('/api/conversations/new', {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                },
                body: JSON.stringify(body),
            });
            if (!response) return;

            data = await response.json();
            if (!response.ok) {
                throw new Error(data.detail || data.message || folderText('creation_failed'));
            }
            if (!data || data.id === undefined || data.id === null) {
                throw new Error(folderText('creation_invalid'));
            }
        } catch (error) {
            // A POST may have reached the server even when the response failed.
            // Never retry it automatically without an idempotency key.
            console.error('Error creating conversation:', error);
            if (typeof NotificationModal !== 'undefined') {
                NotificationModal.error(
                    folderText('creation_failed_title'), folderText('creation_failed_help')
                );
            }
            return;
        }

        try {
            startDate = new Date();
            isCurrentConversationEmpty = true;
            isFirstCall = false;
            
            if (targetFolderId) {
                // If created in folder, reload folder chats and then activate the new chat
                await loadFolderChats(targetFolderId, () => {
                    // Callback executed after folder chats are loaded
                    const newFolderChat = document.querySelector(`.folder-chat-item[data-conversation-id="${data.id}"]`);
                    
                    if (newFolderChat) {
                        // Remove active from all other chats
                        document.querySelectorAll('.active-chat').forEach(el => {
                            el.classList.remove('active-chat');
                        });
                        
                        // Mark this chat as active
                        newFolderChat.classList.add('active-chat');
                        window.selectedChat = newFolderChat;
                    }
                });

                // Update only the conversation count for this specific folder
                await updateFolderConversationCount(targetFolderId);
                
                // Don't add to main conversation list - it's in a folder
            } else {
                // This shouldn't happen since we call original function above
                addConversationElement(data, data.name, null, true);
            }
            
            await continueConversation(data.id, data.name, data.machine);
        } catch (error) {
            console.error('Conversation created, but the chat UI could not be refreshed:', error);
            try {
                await loadChatFolders();
            } catch (refreshError) {
                console.error('Error refreshing folders after chat creation:', refreshError);
            }
        }

        return data;
    };
}

// Function to deselect current folder (useful for other parts of the UI)
function deselectCurrentFolder() {
    currentSelectedFolderId = null;
    
    // Collapse all folders
    document.querySelectorAll('.folder-chats-container').forEach(container => {
        container.style.display = 'none';
    });
    
    // Remove active styling
    document.querySelectorAll('.folder-item').forEach(item => {
        item.classList.remove('folder-selected');
    });
    
    updateNewChatButtonState();
}
