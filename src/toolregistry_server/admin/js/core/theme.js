// ============== Theme & console layout ==============
//
// The scheme and mode live on <html data-scheme data-mode>; the values they
// resolve to live in css/base.css.  Nothing here knows a colour: it only
// keeps the attributes, the stored preference and the controls in sync.
const SCHEMES = ['paper', 'slate'];
const MODES = ['light', 'dark'];

function currentScheme() {
    const value = document.documentElement.getAttribute('data-scheme');
    return SCHEMES.includes(value) ? value : SCHEMES[0];
}

function currentMode() {
    const value = document.documentElement.getAttribute('data-mode');
    return MODES.includes(value) ? value : MODES[0];
}

function applyTheme(scheme, mode) {
    const nextScheme = SCHEMES.includes(scheme) ? scheme : currentScheme();
    const nextMode = MODES.includes(mode) ? mode : currentMode();
    document.documentElement.setAttribute('data-scheme', nextScheme);
    document.documentElement.setAttribute('data-mode', nextMode);
    try {
        localStorage.setItem('toolregistry-scheme', nextScheme);
        localStorage.setItem('toolregistry-mode', nextMode);
    } catch (e) {
        // Private mode or blocked storage: the attribute still applies for
        // this page load, which is what the user asked for.
    }
    syncThemeControls();
}

function setScheme(scheme) {
    applyTheme(scheme, currentMode());
}

function setMode(mode) {
    applyTheme(currentScheme(), mode);
}

function toggleMode() {
    setMode(currentMode() === 'dark' ? 'light' : 'dark');
}

function syncThemeControls() {
    const select = document.getElementById('schemeSwitcher');
    if (select) select.value = currentScheme();
    const next = currentMode() === 'dark' ? 'light' : 'dark';
    const label = t(next === 'dark' ? 'theme.toDark' : 'theme.toLight');
    // The sign-in view carries its own theme button; the icon itself comes
    // from the scheme selectors in CSS, so only the label needs painting.
    ['modeToggle', 'auth-theme'].forEach((id) => {
        const toggle = document.getElementById(id);
        if (!toggle) return;
        toggle.title = label;
        toggle.setAttribute('aria-label', label);
    });
}

// ---------- Console rail (drawer on narrow viewports) ----------
// Drawer behaviour for narrow viewports; on desktop this is inert because
// the CSS only binds .console-open below the 900px breakpoint.
function toggleConsole(force) {
    const app = document.getElementById('app');
    if (!app) return;
    const open = typeof force === 'boolean' ? force : !app.classList.contains('console-open');
    app.classList.toggle('console-open', open);
    const burger = document.getElementById('console-burger');
    if (burger) burger.setAttribute('aria-expanded', open ? 'true' : 'false');
}

function initTheme() {
    syncThemeControls();
}
