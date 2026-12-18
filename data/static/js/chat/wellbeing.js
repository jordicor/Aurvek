(function() {
    'use strict';

    const SAMPLE_MS = 60000;
    const PAUSE_MINUTES = 5;
    // A scroll event can also come from the chat rendering the assistant's reply.
    const INPUTS = ['mousedown', 'keydown', 'input', 'click', 'touchstart', 'wheel'];

    let latestStatus = null;
    let lastInteractionAt = 0;
    let lastActivitySentAt = 0;
    let wakeTimer;
    let modalInstance = null;
    let dialogStatus = null;
    let claiming = false;

    function isEligible() {
        return !window.admin_view && window.user_id && typeof window.currentConversationId !== 'undefined';
    }

    function hasWindowFocus() {
        return document.visibilityState === 'visible' && (!document.hasFocus || document.hasFocus());
    }

    function inCall() {
        return window.WellbeingVoiceActive === true
            || document.getElementById('native-live-start')?.dataset.active === 'true';
    }

    function isClientActive() {
        return hasWindowFocus() && (inCall() || (lastInteractionAt > 0 && Date.now() - lastInteractionAt < SAMPLE_MS));
    }

    function canShow() {
        return isClientActive() && !inCall()
            && document.getElementById('send-button')?.dataset.streaming !== 'true'
            && !document.querySelector('dialog[open], .modal.show, #voice-overlay:not(.hidden)');
    }

    function closeDialog() {
        dialogStatus = null;
        modalInstance?.hide();
    }

    function applyStatus(status) {
        if (latestStatus && status.server_time < latestStatus.server_time) return;
        latestStatus = status;
        if (dialogStatus && (status.active_pause || status.snoozed_until
                || status.session?.id !== dialogStatus.session.id
                || status.session.last_reminder_at !== dialogStatus.session.last_reminder_at
                || status.session.current_severity !== dialogStatus.session.current_severity
                || ['disabled_by_admin', 'disabled_by_user', 'intense_disabled_by_user'].includes(status.reminder.reason))) {
            closeDialog();
        }

        // Do not overwrite disabled states owned by streaming, permissions or locks.
        const form = document.getElementById('form-message');
        if (form) form.inert = status.active_pause && document.getElementById('send-button')?.dataset.streaming !== 'true';
        const notice = document.getElementById('wellbeingPauseStatus');
        if (notice) {
            notice.hidden = !status.active_pause;
            if (status.active_pause) {
                notice.textContent = AurvekI18n.t('chat_widgets.wellbeing.paused_until', {
                    time: new Date(status.pause_until).toLocaleTimeString(AurvekI18n.locale)
                });
            }
        }

        clearTimeout(wakeTimer);
        const until = status.active_pause ? status.pause_until : status.reminder.snoozed_until;
        if (until) {
            // Both timestamps come from the server, independent of the device clock.
            const delay = Math.max(1000, Date.parse(until) - Date.parse(status.server_time) + 250);
            wakeTimer = setTimeout(async () => {
                if (status.active_pause) {
                    if (!await recordAction('pause_completed', status)) await fetchStatus();
                } else if (isClientActive()) {
                    await fetchStatus();
                }
            }, delay);
        }
    }

    async function request(path, body) {
        if (!isEligible()) return null;
        const fetcher = window.secureFetch || window.fetch;
        try {
            const response = await fetcher('/api/wellbeing/' + path, {
                credentials: 'include',
                cache: 'no-store',
                ...(body && {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({conversation_id: Number(window.currentConversationId) || null, ...body})
                })
            });
            if (!response?.ok) return null;
            const status = await response.json();
            applyStatus(status);
            return status;
        } catch (error) {
            console.debug('Wellbeing request failed:', error);
            return null;
        }
    }

    async function fetchStatus() {
        const status = await request('status?client_active=' + (isClientActive() ? '1' : '0'));
        if (status) await maybeShowReminder();
    }

    async function recordClientActivity(activityType = 'user_interaction') {
        const status = await request('activity', {activity_type: activityType});
        if (status) await maybeShowReminder();
        return Boolean(status);
    }

    function reportInactive() {
        lastInteractionAt = 0;
        lastActivitySentAt = 0;
    }

    function handleActivityEvent(event) {
        if (!event.isTrusted || !hasWindowFocus() || event.target.closest?.('#wellbeingReminderModal')) return;
        const now = Date.now();
        lastInteractionAt = now;
        if (now - lastActivitySentAt >= SAMPLE_MS) {
            lastActivitySentAt = now;
            recordClientActivity().then(ok => { if (!ok) lastActivitySentAt = 0; });
        }
    }

    function recordAction(action, status, extra = {}) {
        if (action === 'pause_completed') {
            return request('events', {action, session_id: status.pause_session_id});
        }
        const reminder = status.shown_reminder || status.reminder;
        return request('events', {
            action,
            session_id: status.session.id,
            metadata: {reminder_at: status.session.last_reminder_at},
            severity: reminder.severity,
            threshold_key: reminder.threshold_key,
            threshold_value: reminder.threshold_value,
            observed_value: reminder.observed_value,
            ...extra
        });
    }

    function ensureModal() {
        let modal = document.getElementById('wellbeingReminderModal');
        if (modal) return modal;

        modal = document.createElement('div');
        modal.className = 'modal';
        modal.id = 'wellbeingReminderModal';
        modal.tabIndex = -1;
        modal.setAttribute('aria-labelledby', 'wellbeingReminderTitle');
        modal.setAttribute('aria-hidden', 'true');
        modal.innerHTML = `
            <div class="modal-dialog modal-dialog-centered">
                <div class="modal-content">
                    <div class="modal-header">
                        <h5 class="modal-title" id="wellbeingReminderTitle"></h5>
                        <button type="button" class="btn-close" data-bs-dismiss="modal"></button>
                    </div>
                    <div class="modal-body">
                        <p class="mb-2" id="wellbeingReminderText"></p>
                        <p class="small text-muted mb-0" id="wellbeingReminderReason"></p>
                        <p class="text-danger mb-0" role="alert" id="wellbeingReminderError" hidden></p>
                    </div>
                    <div class="modal-footer">
                        <button type="button" class="btn btn-outline-secondary" id="wellbeingContinueBtn" data-bs-dismiss="modal"></button>
                        <button type="button" class="btn btn-outline-primary" id="wellbeingSnoozeBtn"></button>
                        <button type="button" class="btn btn-primary" id="wellbeingPauseBtn"></button>
                    </div>
                </div>
            </div>
        `;
        document.body.appendChild(modal);
        modal.querySelector('#wellbeingReminderTitle').textContent = AurvekI18n.t('chat_widgets.wellbeing.title');
        modal.querySelector('#wellbeingContinueBtn').textContent = AurvekI18n.t('chat_widgets.wellbeing.continue');
        modal.querySelector('#wellbeingPauseBtn').textContent = AurvekI18n.t(
            'chat_widgets.wellbeing.pause_minutes',
            {count: PAUSE_MINUTES}
        );
        modal.querySelector('.btn-close').setAttribute('aria-label', AurvekI18n.t('common.action.close'));
        modal.addEventListener('hidden.bs.modal', function() {
            const dismissed = dialogStatus;
            dialogStatus = null;
            modalInstance.dispose();
            modalInstance = null;
            if (dismissed) recordAction('reminder_dismissed', dismissed);
        });
        return modal;
    }

    function reminderTitle(severity) {
        if (severity === 'strong') return AurvekI18n.t('chat_widgets.wellbeing.title_strong');
        if (severity === 'prolonged') return AurvekI18n.t('chat_widgets.wellbeing.title_prolonged');
        if (severity === 'intense') return AurvekI18n.t('chat_widgets.wellbeing.title_intense');
        return AurvekI18n.t('chat_widgets.wellbeing.title');
    }

    function reminderText(reminder) {
        const defaultKeys = {
            notice_soft: 'chat_widgets.wellbeing.notice_soft',
            notice_intense: 'chat_widgets.wellbeing.notice_intense',
            notice_prolonged: 'chat_widgets.wellbeing.notice_prolonged',
            notice_strong: 'chat_widgets.wellbeing.notice_strong'
        };
        const key = reminder && defaultKeys[reminder.text_key];
        if (key) return AurvekI18n.t(key);
        return reminder?.text || AurvekI18n.t('chat_widgets.wellbeing.break_suggestion');
    }

    async function maybeShowReminder() {
        if (claiming || modalInstance || !canShow()) return;
        if (!dialogStatus) {
            if (!latestStatus?.reminder.should_show) return;
            claiming = true;
            const claim = await recordAction('reminder_shown', latestStatus);
            claiming = false;
            if (!claim?.shown_reminder || claim.session.id !== latestStatus.session?.id
                    || claim.session.last_reminder_at !== latestStatus.session.last_reminder_at) return;
            dialogStatus = claim;
            if (!canShow()) return;
        }

        const status = dialogStatus;
        const reminder = status.shown_reminder;
        const modal = ensureModal();
        modal.querySelector('#wellbeingReminderTitle').textContent = reminderTitle(reminder.severity);
        modal.querySelector('#wellbeingReminderText').textContent = reminderText(reminder);
        modal.querySelector('#wellbeingReminderReason').textContent = AurvekI18n.t(
            'chat_widgets.wellbeing.active_duration', {minutes: AurvekI18n.formatNumber(reminder.observed_value)}
        );
        const error = modal.querySelector('#wellbeingReminderError');
        error.hidden = true;
        const snooze = modal.querySelector('#wellbeingSnoozeBtn');
        const pause = modal.querySelector('#wellbeingPauseBtn');
        const close = modal.querySelector('.btn-close');
        const proceed = modal.querySelector('#wellbeingContinueBtn');
        close.hidden = proceed.hidden = reminder.requires_pause;
        snooze.hidden = !reminder.allow_snooze;
        snooze.textContent = AurvekI18n.t('chat_widgets.wellbeing.remind_in_minutes', {count: reminder.snooze_minutes});

        async function respond(action, extra) {
            snooze.disabled = pause.disabled = close.disabled = proceed.disabled = true;
            const result = await recordAction(action, status, extra);
            snooze.disabled = pause.disabled = close.disabled = proceed.disabled = false;
            if (result) {
                if (dialogStatus === status) closeDialog();
            } else {
                error.textContent = AurvekI18n.t('common.error.generic');
                error.hidden = false;
            }
        }
        snooze.onclick = () => respond('reminder_snoozed', {snooze_minutes: reminder.snooze_minutes});
        pause.onclick = () => respond('pause_started', {pause_minutes: PAUSE_MINUTES});
        modalInstance = new bootstrap.Modal(modal, {
            backdrop: reminder.requires_pause ? 'static' : true,
            keyboard: !reminder.requires_pause
        });
        modalInstance.show();
    }

    function init() {
        if (!isEligible()) return;
        fetchStatus();
        setInterval(() => {
            if (document.getElementById('voice-status-icon')?.classList.contains('active')
                    || document.getElementById('native-live-start')?.dataset.active === 'true') {
                recordClientActivity('voice_call_active');
            } else if (hasWindowFocus() && (dialogStatus || latestStatus?.active_pause || isClientActive())) {
                fetchStatus();
            }
        }, SAMPLE_MS);

        for (const name of INPUTS) {
            document.addEventListener(name, handleActivityEvent, {passive: true, capture: true});
        }
        document.addEventListener('visibilitychange', () => {
            if (document.visibilityState !== 'visible') reportInactive();
        });
        window.addEventListener('blur', reportInactive);
        window.addEventListener('focus', fetchStatus);
    }

    window.WellbeingReminders = {
        refresh: fetchStatus,
        recordPresence: fetchStatus,
        recordActivity: recordClientActivity,
        reportInactive,
        get latestStatus() {
            return latestStatus;
        },
        get clientActive() {
            return isClientActive();
        }
    };

    document.addEventListener('DOMContentLoaded', init);
})();
