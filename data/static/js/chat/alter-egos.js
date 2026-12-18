/* Change native chat identity without reloading or losing the draft. */
(function(root) {
    'use strict';

    const tr = key => root.AurvekI18n.t(`navigation.${key}`);
    let identities = [];
    let selectedId = null;
    let loading = null;
    let saving = false;

    function menus() {
        return document.querySelectorAll('[data-submenu="alter-egos"]');
    }

    function notify(key) {
        NotificationModal.error(tr('menu.alter_egos'), tr(key));
    }

    function render() {
        menus().forEach(menu => {
            menu.replaceChildren();
            identities.forEach(identity => {
                const item = document.createElement('li');
                const button = document.createElement('button');
                button.type = 'button';
                button.className = 'dropdown-item d-flex align-items-center gap-2';
                button.textContent = identity.id === null ? tr('alter_ego.real_profile') : identity.name;
                button.style.whiteSpace = 'normal';
                button.style.overflowWrap = 'anywhere';
                const active = identity.id === selectedId;
                button.classList.toggle('active', active);
                button.setAttribute('aria-current', String(active));
                const check = document.createElement('span');
                check.className = 'ms-auto';
                check.textContent = active ? '\u2713' : '';
                check.setAttribute('aria-hidden', 'true');
                button.appendChild(check);
                button.addEventListener('click', event => {
                    event.preventDefault();
                    event.stopPropagation();
                    void select(identity);
                });
                item.appendChild(button);
                menu.appendChild(item);
            });
        });
    }

    function showIdentity(identity) {
        selectedId = identity.id;
        root.username = identity.name;
        root.userProfilePicture = identity.profilePicture || '';
        document.querySelectorAll('.sidebar-user .user-info-name').forEach(name => {
            name.textContent = identity.name;
        });
        document.querySelectorAll('.sidebar-user .user-avatar').forEach(avatar => {
            if (identity.profilePicture) {
                const image = document.createElement('img');
                image.src = identity.profilePicture;
                image.alt = '';
                image.className = 'user-avatar-img';
                avatar.replaceChildren(image);
            } else {
                avatar.textContent = identity.name.charAt(0).toUpperCase();
            }
        });
        render();
    }

    function setChoicesDisabled(disabled) {
        menus().forEach(menu => menu.querySelectorAll('button').forEach(button => { button.disabled = disabled; }));
    }

    async function load() {
        if (saving || (loading && !loading.signal.aborted)) return;
        const request = new AbortController();
        loading = request;
        setChoicesDisabled(true);
        try {
            const response = await root.fetch('/api/get-alter-egos', {
                credentials: 'same-origin', signal: request.signal,
            });
            const data = await response.json();
            if (request.signal.aborted) return;
            if (!response.ok || !data.success || data.userId !== root.user_id) {
                throw new Error('Unable to load identities for this account');
            }
            identities = [data.profile, ...data.alterEgos];
            const current = identities.find(item => item.id === data.currentAlterEgoId);
            if (!current) throw new Error('Unknown active identity');
            showIdentity(current);
            if (document.activeElement?.classList.contains('alter-ego-toggle')) {
                document.querySelector('[data-submenu="alter-egos"] .active')?.focus();
            }
        } catch (_error) {
            if (request.signal.aborted) return;
            menus().forEach(menu => {
                menu.replaceChildren();
                const item = document.createElement('li');
                const retry = document.createElement('button');
                retry.type = 'button';
                retry.className = 'dropdown-item';
                retry.textContent = tr('alter_ego.load_failed');
                retry.addEventListener('click', event => {
                    event.stopPropagation();
                    void load();
                });
                item.appendChild(retry);
                menu.appendChild(item);
            });
        } finally {
            if (loading === request) loading = null;
        }
    }

    async function select(identity) {
        if (saving || loading || identity.id === selectedId) return;
        if (document.getElementById('send-button')?.dataset.streaming === 'true'
            || root.WellbeingVoiceActive === true
            || document.getElementById('phone-active-card')?.hidden === false) {
            notify('alter_ego.finish_activity');
            return;
        }
        saving = true;
        setChoicesDisabled(true);
        try {
            const response = await root.fetch('/api/active-alter-ego', {
                method: 'POST', credentials: 'same-origin',
                headers: {
                    'Content-Type': 'application/json',
                    'X-GPTSub-CSRF': document.querySelector('meta[name="aurvek-csrf-token"]').content,
                },
                body: JSON.stringify({ alter_ego_id: identity.id }),
            });
            const data = await response.json();
            if (!response.ok || !data.success || data.currentAlterEgoId !== identity.id) {
                throw new Error('Unable to save identity');
            }
            showIdentity(identity);
        } catch (_error) {
            notify('alter_ego.change_failed');
        } finally {
            saving = false;
            setChoicesDisabled(false);
        }
    }

    function init() {
        document.getElementById('userDropdownDesktop')?.addEventListener('keydown', event => {
            if (event.key === 'Enter' || event.key === ' ') {
                event.preventDefault();
                event.currentTarget.click();
            }
        });
        if (root.admin_view || !menus().length) return;
        // A restored tab can still contain the HTML for a previous selection.
        // The initial page is rendered with the active identity by the server.
        root.addEventListener('pageshow', event => { if (event.persisted) void load(); });
        document.addEventListener('visibilitychange', () => {
            if (document.visibilityState === 'visible') void load();
            else loading?.abort();
        });
        menus().forEach(menu => {
            menu.style.maxWidth = 'min(320px, calc(100vw - 16px))';
            menu.style.maxHeight = 'min(420px, 65vh)';
            menu.style.overflowY = 'auto';
            menu.addEventListener('settings-submenu:show', load);
        });
    }
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
    else init();
})(window);
