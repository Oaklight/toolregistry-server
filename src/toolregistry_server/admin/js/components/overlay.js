// ============== UI Helpers ==============
// Whether the registry has tool discovery enabled.  It decides whether a
// deferred tool is retrievable at all, so the Tools and Schema sections both
// read it; ui.js owns the value.
let _discoverEnabled = false;

function setDiscoverEnabled(enabled) {
    _discoverEnabled = !!enabled;
}

function updateConnectionStatus(connected) {
    const dot = document.getElementById('status-dot');
    const indicator = document.getElementById('status-indicator');
    if (connected) {
        dot.classList.remove('disconnected');
        indicator.title = t('status.connected');
    } else {
        dot.classList.add('disconnected');
        indicator.title = t('status.disconnected');
    }
}

function showToast(message, type = 'success') {
    const container = document.getElementById('toast-container');
    const toast = document.createElement('div');
    toast.className = 'toast ' + type;

    toast.innerHTML = `
        <span class="toast-dot"></span>
        <div class="toast-content">
            <div class="toast-message">${escapeHtml(message)}</div>
        </div>
    `;

    container.appendChild(toast);

    setTimeout(() => {
        toast.classList.add('hiding');
        setTimeout(() => toast.remove(), 300);
    }, 3000);
}

let _modalOnCancel = null;

function showModal(title, content, onConfirm, onCancel) {
    document.getElementById('modal-title').textContent = title;
    document.getElementById('modal-body').innerHTML = content;
    document.getElementById('modal-overlay').classList.add('active');
    _modalOnCancel = onCancel || null;

    const confirmBtn = document.getElementById('modal-confirm');
    confirmBtn.onclick = () => {
        _modalOnCancel = null;
        if (onConfirm) onConfirm();
        closeModal();
    };
}

function showPrompt(title, placeholder, onConfirm) {
    const hint = placeholder ? '<p class="text-muted" style="font-size:var(--text-small);margin-bottom:8px;">' + escapeHtml(placeholder) + '</p>' : '';
    showModal(title, hint + '<input class="input" id="prompt-input" autocomplete="off" style="width:100%;" placeholder="' + escapeHtml(placeholder || '') + '">', () => {
        const v = document.getElementById('prompt-input').value.trim();
        if (!v) return;
        if (onConfirm) onConfirm(v);
    });
    setTimeout(() => document.getElementById('prompt-input')?.focus(), 30);
}

function showConfirm(title, message, onConfirm, variant) {
    const cls = variant === 'danger' ? 'btn-danger' : 'btn-primary';
    document.getElementById('modal-title').textContent = title;
    document.getElementById('modal-body').innerHTML = '<p>' + escapeHtml(message) + '</p>';
    const overlay = document.getElementById('modal-overlay');
    overlay.classList.add('active');
    overlay.dataset.variant = variant || '';
    const confirmBtn = document.getElementById('modal-confirm');
    confirmBtn.className = 'btn ' + cls;
    confirmBtn.onclick = () => { overlay.classList.remove('active'); if (onConfirm) onConfirm(); };
    _modalOnCancel = null;
}

function closeModal(event) {
    if (event && event.target !== event.currentTarget) return;
    const ov = document.getElementById('modal-overlay');
    ov.classList.remove('active');
    const cb = document.getElementById('modal-confirm');
    if (cb) cb.className = 'btn btn-primary';
    if (_modalOnCancel) {
        _modalOnCancel();
        _modalOnCancel = null;
    }
}
