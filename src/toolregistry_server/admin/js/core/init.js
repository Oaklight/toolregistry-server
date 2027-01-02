// ============== Initialization ==============
// Poll a cheap endpoint so an idle tab still notices a dead server.
// A 401 is left alone: the token prompt owns that path.  Hidden tabs do not
// poll: a background admin tab should cost no network or server work.
async function checkConnection() {
    if (document.hidden) return;
    try {
        const response = await fetch(API_BASE + '/api/info', { headers: api.getHeaders() });
        if (response.ok) updateConnectionStatus(true);
        else if (response.status !== 401) updateConnectionStatus(false);
    } catch (e) {
        updateConnectionStatus(false);
    }
}

// Cache /api/info for the page lifetime.  Several panels read it (stats,
// register form, state export); one fetch serves all of them, and a failed
// fetch is retried on the next call.
let _adminInfoPromise = null;
function getAdminInfo({ force = false } = {}) {
    if (force) _adminInfoPromise = null;
    if (!_adminInfoPromise) {
        _adminInfoPromise = api.getInfo().catch((error) => {
            _adminInfoPromise = null;
            throw error;
        });
    }
    return _adminInfoPromise;
}

// Apply the deployment's admin branding (title/subtitle) from
// ``window.__branding`` injected by the server.  Elements whose text comes
// from branding lose their data-i18n attribute so a language switch does not
// replace the operator's choice.
function applyBranding() {
    const b = window.__branding;
    if (!b || typeof b !== 'object') return;
    function setBrandText(id, value) {
        const el = document.getElementById(id);
        if (!el) return;
        el.textContent = value;
        el.removeAttribute('data-i18n');
    }
    const title = typeof b.title === 'string' ? b.title.trim() : '';
    const subtitle = typeof b.subtitle === 'string' ? b.subtitle.trim() : '';
    if (title) {
        setBrandText('brandLoginName', title);
        setBrandText('brandHeaderName', title);
    }
    if (subtitle) {
        setBrandText('brandLoginSubtitle', subtitle);
        setBrandText('brandHeaderSubtitle', subtitle);
    }
    if (title || subtitle) {
        const name = document.getElementById('brandLoginName');
        const sub = document.getElementById('brandLoginSubtitle');
        const parts = [name ? name.textContent : '', sub ? sub.textContent : ''];
        document.title = parts.filter(Boolean).join(' ');
    }
}

document.addEventListener('DOMContentLoaded', async () => {
    initTheme();
    { const el = document.getElementById('langToggle'); if (el) el.textContent = (typeof LANG_LABELS_SHORT !== 'undefined' ? LANG_LABELS_SHORT[currentLang] : currentLang === 'zh' ? '\u4e2d' : 'EN'); const sel = document.getElementById('langSwitcher'); if (sel) sel.value = currentLang; }
    applyI18n();
    applyBranding();
    // Nothing of the panel is rendered until the server accepts a
    // credential: ``authenticate`` either signs in or leaves the sign-in
    // view up (body[data-auth] keeps the shell hidden either way).
    const ready = await authenticate();
    if (!ready) return;
    // Extensions load after the shell is usable: a slow or failing extension
    // must not delay the tools view.
    if (typeof AdminExtensions !== 'undefined') AdminExtensions.load();
    refreshToolsView();
    setInterval(checkConnection, 30000);
    document.addEventListener('visibilitychange', () => {
        if (!document.hidden) checkConnection();
    });
});

// Handle keyboard shortcuts
document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
        closeModal();
        closeDetailModal();
        toggleConsole(false);
    }
});
