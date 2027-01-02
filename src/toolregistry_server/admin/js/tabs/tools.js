// ============== Tools ==============
let _overrideNames = new Set();

// One tools refresh at a time: the initial load and tab switches ask for the
// list from several callers, and a second concurrent request would download
// and render the same payload twice.
let _toolsRefreshInFlight = null;

async function refreshTools() {
    if (_toolsRefreshInFlight) return _toolsRefreshInFlight;
    _toolsRefreshInFlight = (async () => {
        try {
            // Fetch the tool list and overrides in parallel; overrides are a
            // separate record, and a failure there must not hide the list.
            const [data, listing] = await Promise.all([
                api.getTools(),
                api.listOverrides().catch(() => ({ overrides: [] })),
            ]);
            allTools = data.tools || [];
            _overrideNames = new Set((listing.overrides || []).map((o) => o.name));
            updateConnectionStatus(true);
            updateNamespaceFilter(allTools);
            // Re-apply the active search/filters: rendering allTools here
            // left the controls showing a query that no longer applied.
            filterTools();
            return allTools;
        } catch (e) {
            document.getElementById('tools-body').innerHTML =
                `<tr><td colspan="7" class="empty-state"><div class="text-error">${escapeHtml(e.message)}</div></td></tr>`;
            return null;
        } finally {
            _toolsRefreshInFlight = null;
        }
    })();
    return _toolsRefreshInFlight;
}

// Tag color mapping for known ToolTag values
const TAG_CLASSES = {
    'read_only': 'badge-tag-read_only',
    'destructive': 'badge-tag-destructive',
    'slow': 'badge-tag-slow',
    'network': 'badge-tag-network',
    'privileged': 'badge-tag-privileged',
    'file_system': 'badge-tag-file_system',
};

function normalizeTagKey(tag) {
    // Strip "ToolTag." prefix and lowercase for matching
    const key = tag.replace(/^ToolTag\./i, '').toLowerCase();
    return key;
}

// OpenAI and Anthropic accept [A-Za-z0-9_-] only (64 chars max); Gemini also
// allows dots.  A name outside that set is stored as-is, so the row says so.
function isProviderSafeName(name) {
    return /^[A-Za-z0-9_-]{1,64}$/.test(name || '');
}

function sourceBadgeButton(source, visible) {
    if (!visible) return '';
    // Same badge classes as the Sources panel: one colour per source kind
    // across the whole UI.  A button keeps the jump to Sources.
    return `<button type="button" class="badge-source badge-source-${escapeHtml(source)} source-badge-button"
        onclick="focusSources('${escapeJsAttr(source)}')"
        title="${t('source.showInPanel')}">${escapeHtml(source)}</button>`;
}

function renderSourceBadge(source) {
    if (!source) return '';
    const cls = 'badge-source badge-source-' + source;
    return `<span class="${cls}">${escapeHtml(source)}</span>`;
}

// Icons for the tool detail fields.  Each entry is the inner markup of a
// 24x24 stroked SVG; the helper adds the wrapper so every icon matches.
const DETAIL_ICONS = {
    tag: '<path d="M20.59 13.41 13.42 20.58a2 2 0 0 1-2.83 0L2 12V2h10l8.59 8.59a2 2 0 0 1 0 2.82z"/><circle cx="7" cy="7" r="1"/>',
    layers: '<polygon points="12 2 2 7 12 12 22 7 12 2"/><polyline points="2 17 12 22 22 17"/><polyline points="2 12 12 17 22 12"/>',
    code: '<polyline points="16 18 22 12 16 6"/><polyline points="8 6 2 12 8 18"/>',
    plug: '<path d="M12 22v-5"/><path d="M9 7V2"/><path d="M15 7V2"/><path d="M6 13V8h12v5a4 4 0 0 1-4 4h-4a4 4 0 0 1-4-4z"/>',
    power: '<path d="M18.36 6.64a9 9 0 1 1-12.73 0"/><line x1="12" y1="2" x2="12" y2="12"/>',
    shield: '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/>',
    shieldCheck: '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/><polyline points="9 12 11 14 15 10"/>',
    link: '<path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"/><path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"/>',
    ban: '<circle cx="12" cy="12" r="10"/><line x1="4.93" y1="4.93" x2="19.07" y2="19.07"/>',
    info: '<circle cx="12" cy="12" r="10"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/>',
    text: '<line x1="17" y1="10" x2="3" y2="10"/><line x1="21" y1="6" x2="3" y2="6"/><line x1="21" y1="14" x2="3" y2="14"/><line x1="17" y1="18" x2="3" y2="18"/>',
    globe: '<circle cx="12" cy="12" r="10"/><line x1="2" y1="12" x2="22" y2="12"/><path d="M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z"/>',
    zap: '<polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/>',
    brain: '<path d="M9.5 2A2.5 2.5 0 0 0 7 4.5v.55A3 3 0 0 0 5 8a3 3 0 0 0 .5 1.7A3 3 0 0 0 5 15a3 3 0 0 0 2 2.83v.67A2.5 2.5 0 0 0 9.5 21H12V2z"/><path d="M14.5 2A2.5 2.5 0 0 1 17 4.5v.55A3 3 0 0 1 19 8a3 3 0 0 1-.5 1.7A3 3 0 0 1 19 15a3 3 0 0 1-2 2.83v.67A2.5 2.5 0 0 1 14.5 21H12V2z"/>',
    clock: '<circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/>',
    maximize: '<path d="M8 3H5a2 2 0 0 0-2 2v3"/><path d="M21 8V5a2 2 0 0 0-2-2h-3"/><path d="M3 16v3a2 2 0 0 0 2 2h3"/><path d="M16 21h3a2 2 0 0 0 2-2v-3"/>',
    hourglass: '<path d="M6 2h12"/><path d="M6 22h12"/><path d="M6 2c0 5 6 6 6 10s-6 5-6 10"/><path d="M18 2c0 5-6 6-6 10s6 5 6 10"/>',
    search: '<circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/>',
    braces: '<path d="M8 3H7a2 2 0 0 0-2 2v5a2 2 0 0 1-2 2 2 2 0 0 1 2 2v5a2 2 0 0 0 2 2h1"/><path d="M16 3h1a2 2 0 0 1 2 2v5a2 2 0 0 0 2 2 2 2 0 0 0-2 2v5a2 2 0 0 1-2 2h-1"/>',
    sliders: '<line x1="4" y1="21" x2="4" y2="14"/><line x1="4" y1="10" x2="4" y2="3"/><line x1="12" y1="21" x2="12" y2="12"/><line x1="12" y1="8" x2="12" y2="3"/><line x1="20" y1="21" x2="20" y2="16"/><line x1="20" y1="12" x2="20" y2="3"/><line x1="1" y1="14" x2="7" y2="14"/><line x1="9" y1="8" x2="15" y2="8"/><line x1="17" y1="16" x2="23" y2="16"/>',
};

function detailIcon(name) {
    return `<span class="detail-field-icon" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${DETAIL_ICONS[name] || DETAIL_ICONS.info}</svg></span>`;
}

// A label with an icon and a hover explanation.  The title is set twice:
// once in the current language, and once as a data-i18n-title key so a
// language switch updates it with the rest of the panel.
function metaLabel(textKey, hintKey, icon) {
    return `<span class="meta-label" title="${escapeHtml(t(hintKey))}" data-i18n-title="${hintKey}">${detailIcon(icon)}${t(textKey)}</span>`;
}

function detailSectionTitle(textKey, hintKey, icon) {
    return `<div class="detail-section-title" title="${escapeHtml(t(hintKey))}" data-i18n-title="${hintKey}">${detailIcon(icon)}${t(textKey)}</div>`;
}


function renderTagBadges(tags, systemOnly) {
    if (!tags || tags.length === 0) return '';
    let filtered = tags;
    if (systemOnly) {
        filtered = tags.filter(tag => !!TAG_CLASSES[normalizeTagKey(tag)]);
    }
    // Sort: system tags first, then custom tags
    const sorted = [...filtered].sort((a, b) => {
        const aIsSystem = !!TAG_CLASSES[normalizeTagKey(a)];
        const bIsSystem = !!TAG_CLASSES[normalizeTagKey(b)];
        if (aIsSystem && !bIsSystem) return -1;
        if (!aIsSystem && bIsSystem) return 1;
        return a.localeCompare(b);
    });
    return sorted.map(tag => {
        const key = normalizeTagKey(tag);
        const cls = TAG_CLASSES[key] || 'badge-tag-custom';
        const label = TAG_CLASSES[key] ? key : tag;
        return `<span class="badge-tag ${cls}">${escapeHtml(label)}</span>`;
    }).join('');
}

function renderMetaIcons(tool) {
    let icons = '';
    if (tool.locality && tool.locality !== 'any') {
        const cls = tool.locality === 'local' ? 'badge-locality-local' : 'badge-locality-remote';
        icons += `<span class="badge-locality ${cls}" title="${t('meta.localityTitle', {value: tool.locality})}">${tool.locality}</span>`;
    }
    if (tool.is_async) {
        icons += `<span class="meta-icon" title="${t('meta.async')}">async</span>`;
    }
    return icons ? `<span class="tool-meta-icons">${icons}</span>` : '';
}

function renderMetaToggle(toolName, field, checked, disabled) {
    const dis = disabled ? 'disabled' : '';
    const cls = disabled ? 'meta-checkbox meta-checkbox-disabled' : 'meta-checkbox';
    const title = disabled ? t('misc.nativeThought') : '';
    return `<label class="${cls}" style="justify-content: center;" ${title ? `title="${title}"` : ''}>
        <input type="checkbox" ${checked ? 'checked' : ''} ${dis}
            onclick="event.stopPropagation()"
            onchange="toggleToolMeta('${escapeJsAttr(toolName)}', '${field}', this.checked)">
    </label>`;
}

function renderPermissionBadge(perm) {
    if (!perm) return '<span class="placeholder-dash">&mdash;</span>';
    const cls = 'badge-' + perm.result;
    const basis = perm.rule_name ? `${perm.rule_name}: ${perm.reason}` : (perm.reason || '');
    // The API evaluates the policy with {} arguments, so parameter-
    // dependent rules may decide differently for a real call.
    const title = (basis ? basis + ' — ' : '') + t('perm.emptyArgsNote');
    return `<span class="${cls}" title="${escapeHtml(title)}">${perm.result}</span>`;
}

function renderTools(tools, filtersActive = false) {
    const tbody = document.getElementById('tools-body');

    if (tools.length === 0) {
        tbody.innerHTML = `
            <tr><td colspan="7" class="empty-state">
                <div class="empty-state-icon">${filtersActive ? t('empty.filteredTools') : t('empty.tools')}</div>
                <div class="empty-state-text">${filtersActive ? t('empty.filteredToolsHint') : t('empty.toolsHint')}</div>
                ${filtersActive ? `<button class="btn btn-secondary btn-sm" style="margin-top:12px;" onclick="clearToolFilters()">${t('btn.clearFilters')}</button>` : ''}
            </td></tr>`;
        return;
    }

    // Group: standalone tools (no namespace) go under "default", rest by namespace
    const nsMap = {};
    tools.forEach(t => {
        const ns = t.namespace || 'default';
        if (!nsMap[ns]) nsMap[ns] = [];
        nsMap[ns].push(t);
    });

    let html = '';

    // Render all groups (default first, then sorted)
    const nsKeys = Object.keys(nsMap).sort((a, b) => {
        if (a === 'default') return -1;
        if (b === 'default') return 1;
        return a.localeCompare(b);
    });

    nsKeys.forEach(ns => {
        const children = nsMap[ns];
        const allEnabled = children.every(t => t.enabled);
        const allThink = children.every(t => t.think_augment);
        const anyThink = children.some(t => t.think_augment);
        const allDefer = children.every(t => t.defer);
        const anyDefer = children.some(t => t.defer);
        const nsId = 'ns-' + ns.replace(/[^a-zA-Z0-9_]/g, '_');
        const isDefault = ns === 'default';
        const nsSources = [...new Set(children.map(t => t.source))];
        const nsSourceBadge = nsSources.length === 1 ? renderSourceBadge(nsSources[0]) : '';
        html += `
        <tr class="ns-row" onclick="toggleNsGroup('${nsId}')">
            <td><span class="ns-chevron">${SVG_CHEVRON}</span></td>
            <td>
                <button type="button" class="ns-link" onclick="event.stopPropagation(); gotoSources({ namespace: '${escapeJsAttr(ns)}' })" title="${t('ns.viewSource')}">${escapeHtml(ns)}</button>
                ${nsSourceBadge ? sourceBadgeButton(nsSources[0], true) : ''}
                <span class="text-muted" style="margin-left: 8px; font-size: var(--text-small);">${children.length > 1 ? t('misc.toolCountPlural', {count: children.length}) : t('misc.toolCount', {count: children.length})}</span>
            </td>
            <td class="col-think" onclick="event.stopPropagation()">
                <label class="meta-checkbox" style="justify-content: center;" title="${t('misc.thinkAugmentedAll')}">
                    <input type="checkbox" ${allThink ? 'checked' : ''} data-indeterminate="${anyThink && !allThink}"
                        onchange="toggleNamespaceMeta('${escapeJsAttr(ns)}', 'think_augment', this.checked)">
                </label>
            </td>
            <td class="col-defer" onclick="event.stopPropagation()">
                <label class="meta-checkbox" style="justify-content: center;" title="${t('misc.deferredAll')}">
                    <input type="checkbox" ${allDefer ? 'checked' : ''} data-indeterminate="${anyDefer && !allDefer}"
                        onchange="toggleNamespaceMeta('${escapeJsAttr(ns)}', 'defer', this.checked)">
                </label>
            </td>
            <td class="col-permission"></td>
            <td>
                ${isDefault ? '' : `<label class="toggle-switch toggle-ns" title="${allEnabled ? t('misc.clickToDisableAll') : t('misc.clickToEnableAll')}" onclick="event.stopPropagation()">
                    <input type="checkbox" ${allEnabled ? 'checked' : ''}
                        onchange="toggleNamespace('${escapeJsAttr(ns)}', this.checked)">
                    <span class="toggle-slider"></span>
                </label>`}
            </td>
            <td class="col-reason"></td>
        </tr>`;

        children.forEach(tool => {
            const shortName = (!isDefault && (tool.name.startsWith(ns + '-') || tool.name.startsWith(ns + '.')))
                ? tool.name.slice(ns.length + 1) : tool.name;
            const tagBadges = renderTagBadges(tool.tags, true);
            const metaIcons = renderMetaIcons(tool);
            const permBadge = renderPermissionBadge(tool.permission);
            const sourceBadge = nsSources.length > 1 ? renderSourceBadge(tool.source) : '';
            const nameWarning = isProviderSafeName(tool.name)
                ? ''
                : `<span class="badge-name-warning" title="${t('tools.unsafeNameHint')}">!</span>`;
            html += `
        <tr class="ns-child-row" data-ns-group="${nsId}">
            <td></td>
            <td>
                <div class="tool-name-cell">
                    <span class="ns-child-name-link" onclick="event.stopPropagation(); showToolDetailModal('${escapeJsAttr(tool.name)}')">${escapeHtml(shortName)}</span>
                    ${nameWarning}
                    <span class="tool-tags">
                        ${_overrideNames.has(tool.name) ? `<span class="badge-override">${t('override.badge')}</span>` : ''}
                        <span class="tool-badges">${tagBadges}</span>
                        ${sourceBadgeButton(tool.source, nsSources.length > 1)}
                        ${metaIcons}
                    </span>
                </div>
            </td>
            <td class="col-think" onclick="event.stopPropagation()">${renderMetaToggle(tool.name, 'think_augment', tool.think_augment, false)}</td>
            <td class="col-defer" onclick="event.stopPropagation()">${renderMetaToggle(tool.name, 'defer', tool.defer, false)}</td>
            <td>${permBadge}</td>
            <td>
                <label class="toggle-switch" title="${tool.enabled ? t('misc.clickToDisable') : t('misc.clickToEnable')}">
                    <input type="checkbox" ${tool.enabled ? 'checked' : ''}
                        onchange="toggleTool('${escapeJsAttr(tool.name)}', this.checked)">
                    <span class="toggle-slider"></span>
                </label>
            </td>
            <td class="col-reason"><span class="col-reason-text" title="${escapeHtml(tool.reason || '')}">${tool.reason ? escapeHtml(tool.reason) : '<span class="placeholder-dash">&mdash;</span>'}</span></td>
        </tr>`;
        });
    });

    tbody.innerHTML = html;
    // Namespace checkboxes are tri-state: some children on means
    // indeterminate, which can only be set from script.
    tbody.querySelectorAll('input[data-indeterminate="true"]').forEach(cb => {
        cb.indeterminate = true;
    });
    // Keep whatever expand/collapse state the operator chose; a refresh used
    // to force every group open again.
    if (_allExpanded) expandAllGroups();
    else collapseAllGroups();
}

function toggleNsGroup(nsId) {
    const rows = document.querySelectorAll(`[data-ns-group="${nsId}"]`);
    const parentRow = rows.length > 0 ? rows[0].previousElementSibling : null;
    // Walk up to find the .ns-row
    let nsRow = parentRow;
    while (nsRow && !nsRow.classList.contains('ns-row')) {
        nsRow = nsRow.previousElementSibling;
    }
    if (!nsRow) return;

    const isExpanded = nsRow.classList.toggle('expanded');
    rows.forEach(row => row.classList.toggle('visible', isExpanded));
}

let _allExpanded = true;

function expandAllGroups() {
    document.querySelectorAll('.ns-row').forEach(row => row.classList.add('expanded'));
    document.querySelectorAll('.ns-child-row').forEach(row => row.classList.add('visible'));
    _allExpanded = true;
    updateToggleBtn();
}

function collapseAllGroups() {
    document.querySelectorAll('.ns-row').forEach(row => row.classList.remove('expanded'));
    document.querySelectorAll('.ns-child-row').forEach(row => row.classList.remove('visible'));
    _allExpanded = false;
    updateToggleBtn();
}

function toggleAllGroups() {
    if (_allExpanded) { collapseAllGroups(); } else { expandAllGroups(); }
}

function updateToggleBtn() {
    const btn = document.getElementById('toggle-expand-btn');
    const icon = document.getElementById('toggle-expand-icon');
    if (!btn || !icon) return;
    if (_allExpanded) {
        btn.title = t('misc.collapseAll');
        icon.innerHTML = '<path d="M4 7l4-4 4 4"/><path d="M4 13l4-4 4 4"/>';
    } else {
        btn.title = t('misc.expandAll');
        icon.innerHTML = '<path d="M4 3l4 4 4-4"/><path d="M4 9l4 4 4-4"/>';
    }
}

// Coalesce rapid filter input into one render per animation frame.
let _filterFrame = 0;
function filterTools() {
    if (typeof requestAnimationFrame === 'function') {
        if (_filterFrame) return;
        _filterFrame = requestAnimationFrame(() => {
            _filterFrame = 0;
            filterToolsNow();
        });
        return;
    }
    filterToolsNow();
}

function filterToolsNow() {
    const search = document.getElementById('tool-search').value.toLowerCase();
    const namespace = document.getElementById('namespace-filter').value;
    const status = document.getElementById('status-filter').value;
    const tag = document.getElementById('tag-filter').value;
    const locality = document.getElementById('locality-filter').value;
    const source = document.getElementById('source-filter').value;

    const filtered = allTools.filter(tool => {
        const matchSearch = tool.name.toLowerCase().includes(search);
        const matchNamespace = !namespace || (tool.namespace || 'default') === namespace;
        const matchStatus = !status ||
            (status === 'enabled' && tool.enabled) ||
            (status === 'disabled' && !tool.enabled);
        const matchTag = !tag || (tool.tags && tool.tags.includes(tag));
        const matchLocality = !locality || tool.locality === locality;
        const matchSource = !source || tool.source === source;
        return matchSearch && matchNamespace && matchStatus && matchTag && matchLocality && matchSource;
    });

    const filtersActive = Boolean(search || namespace || status || tag || locality || source);
    renderTools(filtered, filtersActive);
}

function clearToolFilters() {
    ['tool-search', 'namespace-filter', 'status-filter', 'tag-filter', 'locality-filter', 'source-filter']
        .forEach(id => { document.getElementById(id).value = ''; });
    filterTools();
}

// Source kinds are shown only when they occur in the live registry.  A
// deployment without LangChain tools should not offer a LangChain filter.
const SOURCE_KIND_LABELS = {
    native: 'filter.sourceNative',
    python: 'filter.sourceNative',
    mcp: 'filter.sourceMcp',
    openapi: 'filter.sourceOpenapi',
    langchain: 'filter.sourceLangchain',
};

function sourceKindLabel(kind) {
    const key = SOURCE_KIND_LABELS[kind];
    return key ? t(key) : kind;
}

function fillSourceKindSelect(id, allLabelKey, kinds, current) {
    const select = document.getElementById(id);
    if (!select) return;
    const sorted = [...new Set(kinds.filter(Boolean))].sort();
    select.innerHTML = `<option value="">${t(allLabelKey)}</option>` +
        sorted.map((kind) => `<option value="${escapeHtml(kind)}">${escapeHtml(sourceKindLabel(kind))}</option>`).join('');
    select.value = sorted.includes(current) ? current : '';
}

function updateNamespaceFilter(tools) {
    const namespaces = [...new Set(tools.map(t => t.namespace || 'default'))].sort((a, b) => {
        if (a === 'default') return -1;
        if (b === 'default') return 1;
        return a.localeCompare(b);
    });
    const select = document.getElementById('namespace-filter');
    const currentValue = select.value;

    select.innerHTML = `<option value="">${t('filter.allNamespaces')}</option>` +
        namespaces.map(ns => `<option value="${escapeHtml(ns)}">${escapeHtml(ns)}</option>`).join('');

    select.value = currentValue;

    // Update the source filter from the sources actually registered.
    const sourceSelect = document.getElementById('source-filter');
    fillSourceKindSelect(
        'source-filter',
        'filter.allSources',
        tools.map((tool) => tool.source),
        sourceSelect ? sourceSelect.value : '',
    );

    // Update tag filter
    const allTags = [...new Set(tools.flatMap(t => t.tags || []))].sort();
    const tagSelect = document.getElementById('tag-filter');
    const currentTag = tagSelect.value;
    tagSelect.innerHTML = `<option value="">${t('filter.allTags')}</option>` +
        allTags.map(tag => `<option value="${escapeHtml(tag)}">${escapeHtml(tag)}</option>`).join('');
    tagSelect.value = currentTag;
}

function showDisableToolModal(name) {
    showModal(t('modal.disableTool'), `
        <div class="form-group">
            <label class="form-label">${t('modal.toolLabel')}<strong>${escapeHtml(name)}</strong></label>
        </div>
        <div class="form-group">
            <label class="form-label">${t('label.reasonOptional')}</label>
            <input type="text" class="input" id="disable-reason" placeholder="${t('label.enterReason')}">
        </div>
    `, async () => {
        const reason = document.getElementById('disable-reason').value;
        await disableTool(name, reason);
    }, () => {
        // On cancel, revert the toggle visually
        refreshTools();
    });
}

async function toggleTool(name, checked) {
    if (checked) {
        await enableTool(name);
    } else {
        showDisableToolModal(name);
    }
}

async function toggleNamespace(ns, checked) {
    if (checked) {
        await enableNamespace(ns);
    } else {
        showDisableNamespaceModal(ns);
    }
}

async function toggleToolMeta(name, field, value) {
    try {
        await api.updateToolMetadata(name, { [field]: value });
        showToast(t('toast.metaUpdated', {field, name, state: value ? t('meta.enabled') : t('meta.disabled')}), 'success');
        refreshTools();
    } catch (e) {
        showToast(e.message, 'error');
        refreshTools();
    }
}

async function toggleNamespaceMeta(ns, field, value) {
    try {
        await api.updateNamespaceMetadata(ns, { [field]: value });
        showToast(t('toast.nsMetaUpdated', {field, name: ns, state: value ? t('meta.enabled') : t('meta.disabled')}), 'success');
        refreshTools();
    } catch (e) {
        showToast(e.message, 'error');
        refreshTools();
    }
}

async function enableTool(name) {
    try {
        await api.enableTool(name);
        showToast(t('toast.toolEnabled', {name}), 'success');
        refreshToolsView();
    } catch (e) {
        showToast(e.message, 'error');
        refreshTools();
    }
}

async function disableTool(name, reason) {
    try {
        await api.disableTool(name, reason);
        showToast(t('toast.toolDisabled', {name}), 'success');
        refreshToolsView();
    } catch (e) {
        showToast(e.message, 'error');
    }
}

// Namespace-level enable/disable.  The registry keys these on the namespace
// name, and is_enabled() then reports every tool in it as disabled.
async function enableNamespace(ns) {
    try {
        const result = await api.enableNamespace(ns);
        showToast(
            t('toast.nsEnabled', {name: ns, count: result.tools_enabled ?? 0}),
            'success',
        );
        const skipped = result.skipped_missing_env || [];
        if (skipped.length) {
            showToast(t('toast.nsSkippedEnv', {count: skipped.length}), 'warning');
        }
        refreshToolsView();
        if (typeof refreshSources === 'function') refreshSources();
    } catch (e) {
        showToast(e.message, 'error');
        refreshTools();
    }
}

async function disableNamespace(ns, reason) {
    try {
        const result = await api.disableNamespace(ns, reason);
        showToast(
            t('toast.nsDisabled', {name: ns, count: result.tools_affected ?? 0}),
            'success',
        );
        refreshToolsView();
        if (typeof refreshSources === 'function') refreshSources();
    } catch (e) {
        showToast(e.message, 'error');
        refreshTools();
    }
}

function showDisableNamespaceModal(ns) {
    showModal(t('modal.disableNamespace'), `
        <div class="form-group">
            <label class="form-label">${t('modal.namespaceLabel')}<strong>${escapeHtml(ns)}</strong></label>
        </div>
        <div class="form-group">
            <label class="form-label">${t('label.reasonOptional')}</label>
            <input type="text" class="input" id="disable-reason" placeholder="${t('label.enterReason')}">
        </div>
    `, async () => {
        const reason = document.getElementById('disable-reason').value;
        await disableNamespace(ns, reason);
    }, () => {
        // On cancel, revert the toggle visually
        refreshTools();
    });
}


// ============== Stats ==============
async function refreshStats(tools = null) {
    try {
        if (!tools) {
            const data = await api.getTools();
            tools = data.tools || [];
        }
        const enabled = tools.filter(t => t.enabled).length;
        const disabled = tools.filter(t => !t.enabled).length;
        const namespaces = new Set(tools.map(t => t.namespace).filter(Boolean)).size;
        const deferred = tools.filter(t => t.defer);

        try {
            const info = typeof getAdminInfo === 'function'
                ? await getAdminInfo()
                : await api.getInfo();
            _discoverEnabled = !!info.discover_enabled;
        } catch (e) {
            _discoverEnabled = false;
        }
        renderDeferredWarning(deferred.length);

        // Each card links to where its number comes from: the tools list
        // filtered by status, or the namespaces panel.
        document.getElementById('stats-grid').innerHTML = `
            <button type="button" class="stat-card" onclick="showToolsByStatus('')" title="${t('stat.showAll')}">
                <div class="stat-value">${tools.length}</div>
                <div class="stat-label">${t('stat.totalTools')}</div>
            </button>
            <button type="button" class="stat-card" onclick="showToolsByStatus('enabled')" title="${t('stat.showEnabled')}">
                <div class="stat-value text-success">${enabled}</div>
                <div class="stat-label">${t('stat.enabled')}</div>
            </button>
            <button type="button" class="stat-card" onclick="showToolsByStatus('disabled')" title="${t('stat.showDisabled')}">
                <div class="stat-value text-error">${disabled}</div>
                <div class="stat-label">${t('stat.disabled')}</div>
            </button>
            <button type="button" class="stat-card" onclick="showNamespaceSummary()" title="${t('stat.showNamespaces')}">
                <div class="stat-value">${namespaces}</div>
                <div class="stat-label">${t('stat.namespaces')}</div>
            </button>
        `;
    } catch (e) {
        document.getElementById('stats-grid').innerHTML =
            `<div class="stat-card"><div class="stat-label text-error">${escapeHtml(e.message)}</div></div>`;
    }
}


// Reload tools and stats from one /api/tools response.  Callers that change
// tool state use this instead of invoking both refreshes, halving the traffic
// and the number of table renders.
async function refreshToolsView() {
    const tools = await refreshTools();
    if (tools) await refreshStats(tools);
}


// Every section links into this one through gotoTools: the overview cards,
// the Namespaces counts, the Sources cards and the Register result all land
// here with the filter that explains the number they came from.
function setFilterValue(id, value, allowNewOption) {
    const select = document.getElementById(id);
    if (!select) return;
    if (allowNewOption && value && value !== '') {
        if (![...select.options].some((option) => option.value === value)) {
            select.add(new Option(value, value));
        }
    }
    select.value = value || '';
}

function gotoTools(filters = {}) {
    switchTab('tools');
    setFilterValue('namespace-filter', filters.namespace, true);
    setFilterValue('source-filter', filters.source, true);
    setFilterValue('status-filter', filters.status);
    const search = document.getElementById('tool-search');
    if (search) search.value = filters.search || '';
    filterTools();
}

function showToolsByStatus(status) {
    gotoTools({ status });
}

// The overview's namespace card is the namespace view now that the panel has
// folded into this list: it collapses every group, leaving the namespace rows
// as the summary.
function showNamespaceSummary() {
    switchTab('tools');
    setFilterValue('namespace-filter', '');
    setFilterValue('status-filter', '');
    const search = document.getElementById('tool-search');
    if (search) search.value = '';
    _allExpanded = false;
    filterTools();
}

function showToolsForNamespace(namespace, status) {
    gotoTools({ namespace, status });
}


// ============== Tool Detail Modal ==============
// Bumped on every dialog render; late async work compares it before it writes.
let _detailRenderToken = 0;

async function showToolDetailModal(toolName) {
    const token = ++_detailRenderToken;
    try {
        const tool = await api.getTool(toolName);
        const titleEl = document.getElementById('detail-title');
        titleEl.textContent = tool.name;
        // The header ellipsizes a long name; the tooltip keeps it readable.
        titleEl.title = tool.name;

        // The override record is not part of the tool payload; ask for it so
        // the modal can offer Restore only when there is something to restore.
        let overridden = false;
        try {
            const listing = await api.listOverrides();
            overridden = (listing.overrides || []).some((o) => o.name === tool.name);
        } catch (e) {
            overridden = false;
        }

        const meta = tool.metadata || {};
        const systemTags = (meta.tags || []);
        const customTags = (meta.custom_tags || []);

        let html = '';

        const perm = tool.permission;
        const permHtml = perm
            ? `<span class="badge-${perm.result}">${perm.result}</span>${perm.rule_name ? ` <span class="text-muted" style="font-size: var(--text-small);">(${escapeHtml(perm.rule_name)})</span>` : ''}`
            : `<span class="text-muted">${t('detail.noPolicy')}</span>`;

        // Basic info
        html += `<div class="detail-section">
            ${detailSectionTitle('detail.basicInfo', 'detail.basicInfoHint', 'info')}
            <div class="metadata-grid">
                <div class="meta-item">${metaLabel('detail.name', 'detail.nameHint', 'tag')}<span class="meta-value">${escapeHtml(tool.name)}</span></div>
                <div class="meta-item">${metaLabel('detail.namespace', 'detail.namespaceHint', 'layers')}<span class="meta-value">${escapeHtml(tool.namespace || 'default')}</span></div>
                <div class="meta-item">${metaLabel('detail.methodName', 'detail.methodNameHint', 'code')}<span class="meta-value">${escapeHtml(tool.method_name || tool.name)}</span></div>
                <div class="meta-item">${metaLabel('detail.source', 'detail.sourceHint', 'plug')}<span class="meta-value">${renderSourceBadge(meta.source || 'native')}</span></div>
                <div class="meta-item">${metaLabel('detail.status', 'detail.statusHint', 'power')}<span class="meta-value">${tool.enabled ? `<span class="text-success">${t('stat.enabled')}</span>` : `<span class="text-error">${t('stat.disabled')}</span>`}</span></div>
                <div class="meta-item">${metaLabel('detail.permission', 'detail.permissionHint', 'shield')}<span class="meta-value">${permHtml}</span></div>
            </div>
            ${meta.source_detail ? `<div class="meta-item mt-2">${metaLabel('detail.sourceDetail', 'detail.sourceDetailHint', 'link')}<span class="meta-value" style="word-break: break-all;">${escapeHtml(meta.source_detail)}</span></div>` : ''}
            ${tool.reason ? `<div class="meta-item mt-2">${metaLabel('detail.disableReason', 'detail.disableReasonHint', 'ban')}<span class="meta-value text-error">${escapeHtml(tool.reason)}</span></div>` : ''}
            ${perm && perm.reason ? `<div class="meta-item mt-2">${metaLabel('detail.permReason', 'detail.permReasonHint', 'info')}<span class="meta-value">${escapeHtml(perm.reason)}</span></div>` : ''}
            <div class="mt-2">${metaLabel('detail.description', 'detail.descriptionHint', 'text')}<p style="font-size: var(--text-body); margin-top: 4px;">${escapeHtml(tool.description || '')}</p></div>
        </div>`;

        // Metadata
        html += `<div class="detail-section">
            ${detailSectionTitle('detail.metadata', 'detail.metadataHint', 'sliders')}
            <div class="metadata-grid">
                <div class="meta-item">${metaLabel('detail.locality', 'detail.localityHint', 'globe')}<span class="meta-value">${meta.locality || 'any'}</span></div>
                <div class="meta-item">${metaLabel('detail.async', 'detail.asyncHint', 'zap')}<span class="meta-value">${meta.is_async ? t('meta.yes') : t('meta.no')}</span></div>
                <div class="meta-item">${metaLabel('detail.concurrencySafe', 'detail.concurrencySafeHint', 'shieldCheck')}<span class="meta-value">${meta.is_concurrency_safe !== false ? t('meta.yes') : t('meta.no')}</span></div>
                <div class="meta-item">${metaLabel('detail.thinkAugment', 'detail.thinkAugmentHint', 'brain')}<span class="meta-value"><label class="meta-checkbox"><input type="checkbox" ${meta.think_augment ? 'checked' : ''} onchange="toggleToolMeta('${escapeJsAttr(tool.name)}', 'think_augment', this.checked)"></label></span></div>
                <div class="meta-item">${metaLabel('detail.timeout', 'detail.timeoutHint', 'clock')}<span class="meta-value">${meta.timeout != null ? meta.timeout + 's' : 'None'}</span></div>
                <div class="meta-item">${metaLabel('detail.maxResultSize', 'detail.maxResultSizeHint', 'maximize')}<span class="meta-value">${meta.max_result_size != null ? meta.max_result_size + ' chars' : 'None'}</span></div>
                <div class="meta-item">${metaLabel('detail.deferred', 'detail.deferredHint', 'hourglass')}<span class="meta-value"><label class="meta-checkbox"><input type="checkbox" ${meta.defer ? 'checked' : ''} onchange="toggleToolMeta('${escapeJsAttr(tool.name)}', 'defer', this.checked)"></label></span></div>
                <div class="meta-item" style="grid-column:1/-1;">${metaLabel('detail.searchHint', 'detail.searchHintHint', 'search')}<span class="meta-value" style="display:flex;gap:4px;align-items:center;margin-top:2px;">
                    <input type="text" id="sh-modal-${escapeHtml(tool.name)}" value="${escapeHtml(meta.search_hint || '')}" placeholder="${t('detail.searchHintPlaceholder')}"
                        style="flex:1;padding:3px 7px;font-size:var(--text-small);border:1px solid var(--border);border-radius:var(--radius-sm);background:var(--bg-secondary);color:var(--text-primary);"
                        onkeydown="if(event.key==='Enter')saveSearchHint('${escapeJsAttr(tool.name)}',this,false)">
                    <button class="btn btn-secondary btn-sm" onclick="saveSearchHint('${escapeJsAttr(tool.name)}',document.getElementById('sh-modal-${escapeJsAttr(tool.name)}'),false)">${t('btn.apply')}</button>
                </span></div>
            </div>
            ${systemTags.length > 0 ? `<div class="mt-2">${metaLabel('detail.tags', 'detail.tagsHint', 'tag')}<div style="margin-top: 4px;">${renderTagBadges(systemTags)}</div></div>` : ''}
            ${customTags.length > 0 ? `<div class="mt-2">${metaLabel('detail.customTags', 'detail.customTagsHint', 'tag')}<div style="margin-top: 4px;">${renderTagBadges(customTags)}</div></div>` : ''}
            ${meta.extra && Object.keys(meta.extra).length > 0 ? `<div class="mt-2">${metaLabel('detail.extra', 'detail.extraHint', 'braces')}<pre style="margin-top: 4px; background: var(--bg-primary); padding: 8px; border-radius: var(--radius-sm); font-size: var(--text-small);">${escapeHtml(JSON.stringify(meta.extra, null, 2))}</pre></div>` : ''}
        </div>`;

        // Schema (collapsible)
        html += `<div class="detail-section">
            <div class="schema-toggle" onclick="this.classList.toggle('expanded'); this.nextElementSibling.classList.toggle('visible');">
                <span class="expand-icon">${SVG_CHEVRON}</span>
                <span class="detail-section-title" style="margin-bottom: 0;" title="${escapeHtml(t('detail.schemaHint'))}" data-i18n-title="detail.schemaHint">${detailIcon('code')}${t('detail.schema')}</span>
            </div>
            <div class="schema-content">
                <pre style="background: var(--bg-sunken); color: var(--text-primary); border: 1px solid var(--border); padding: 12px; border-radius: var(--radius-sm); font-size: var(--text-small); overflow-x: auto; white-space: pre-wrap; font-family: var(--font-mono);">${escapeHtml(JSON.stringify(tool.schema, null, 2))}</pre>
            </div>
        </div>`;

        // The override controls sit in the modal header, next to the name they
        // change.  They used to be a section at the bottom, which buried the
        // one action an operator opens the modal for.
        const actions = document.getElementById('detail-actions');
        if (actions) {
            actions.innerHTML = `
                ${overridden ? `<span class="badge-tag-slow">${t('override.badge')}</span>` : ''}
                <button class="btn btn-secondary btn-sm" onclick="openOverrideModal('${escapeJsAttr(tool.name)}')">${t('override.edit')}</button>
                ${overridden ? `<button class="btn btn-danger btn-sm" onclick="restoreToolOverride('${escapeJsAttr(tool.name)}')">${t('override.restore')}</button>` : ''}`;
        }

        document.getElementById('detail-body').innerHTML = html;
        document.getElementById('detail-overlay').classList.add('active');
        appendToolCallSection(tool.name, token);
    } catch (e) {
        showToast(t('toast.detailFailed', {error: e.message}), 'error');
    }
}

function closeDetailModal(event) {
    if (event && event.target !== event.currentTarget) return;
    _detailRenderToken += 1;
    document.getElementById('detail-overlay').classList.remove('active');
}


// A deferred tool is left out of the schema, and only discover_tools can
// bring it back.  With discovery off, nothing registers that tool, so the
// defer flag makes the tool unreachable rather than deferred.
function renderDeferredWarning(deferredCount) {
    const box = document.getElementById('deferred-warning');
    if (!box) return;
    if (deferredCount === 0 || _discoverEnabled) {
        box.style.display = 'none';
        box.innerHTML = '';
        return;
    }
    box.style.display = '';
    box.innerHTML = `<strong>${t('discovery.offTitle', { count: deferredCount })}</strong>
        <span>${inlineIdentifiers(t('discovery.offHint'))}</span>
        <button class="btn btn-secondary btn-sm" style="margin-left:auto;"
                onclick="enableToolDiscovery()">${t('discovery.enable')}</button>`;
}

// The Settings page states the same thing in full; the notices in Tools and
// Schema stay as shortcuts.  Rendering reads /api/discovery so the count and
// the buttons agree with the registry rather than with a cached flag.
async function refreshDiscoveryCard() {
    const badge = document.getElementById('discovery-state');
    if (!badge) return;
    const hint = document.getElementById('discovery-hint');
    const deferred = document.getElementById('discovery-deferred');
    hint.innerHTML = inlineIdentifiers(t('discovery.cardHint'));
    try {
        const data = await api.getDiscovery();
        setDiscoverEnabled(data.enabled);
        badge.textContent = data.enabled ? t('discovery.stateOn') : t('discovery.stateOff');
        badge.className = 'badge ' + (data.enabled ? 'badge-success' : 'badge-neutral');
        deferred.textContent = t('discovery.deferredCount', { count: data.deferred_count ?? 0 });
        document.querySelectorAll('#discovery-mode > div').forEach((el) => {
            el.classList.toggle('active', el.dataset.mode === data.mode);
        });
    } catch (e) {
        badge.textContent = '';
    }
}

// The Settings card chooses the mode.  The notices in Tools and Schema keep
// their one-click enable/disable, which pin the mode to on or off.
async function setDiscoveryMode(mode) {
    try {
        const data = await api.setDiscoveryMode(mode);
        setDiscoverEnabled(data.enabled);
        await refreshToolsView();
        await refreshDiscoveryCard();
        if (typeof _activeSchemaSubTab !== 'undefined' && _activeSchemaSubTab === 'discover') {
            loadDiscover();
        }
    } catch (e) {
        showToast(e.message, 'error');
        refreshDiscoveryCard();
    }
}

// Enabling is a registry change, not a config edit: it registers
// discover_tools and call_deferred immediately and builds the index lazily.
async function enableToolDiscovery() {
    try {
        const result = await api.enableDiscovery();
        showToast(t('discovery.enabled', { count: result.registered?.length ?? 2 }), 'success');
        _discoverEnabled = true;
        await refreshToolsView();
        refreshDiscoveryCard();
        if (typeof _activeSchemaSubTab !== 'undefined' && _activeSchemaSubTab === 'discover') {
            loadDiscover();
        }
    } catch (e) {
        showToast(e.message, 'error');
    }
}

async function disableToolDiscovery() {
    const proceed = confirm(t('discovery.disableConfirm'));
    if (!proceed) return;
    try {
        const result = await api.disableDiscovery();
        _discoverEnabled = false;
        showToast(
            result.unreachable
                ? t('discovery.disabledWithDeferred', { count: result.unreachable })
                : t('discovery.disabled'),
            result.unreachable ? 'warning' : 'success',
        );
        await refreshToolsView();
        refreshDiscoveryCard();
        if (typeof _activeSchemaSubTab !== 'undefined' && _activeSchemaSubTab === 'discover') {
            loadDiscover();
        }
    } catch (e) {
        showToast(e.message, 'error');
    }
}

// ============== Tool override ==============
// An override swaps the registered definition for an edited copy and keeps
// the displaced one, so Restore puts the source's own definition back.
async function openOverrideModal(name) {
    let tool;
    try {
        tool = await api.getTool(name);
    } catch (e) {
        showToast(e.message, 'error');
        return;
    }
    const meta = tool.metadata || {};
    const tags = (meta.tags || [])
        .map((tag) => normalizeTagKey(tag))
        .join(', ');
    const customTags = (meta.custom_tags || []).join(', ');
    const currentTitle = meta.title || '';

    // Execution hints are tri-state: an empty selection means "unset", which
    // lets the registry derive the value from tags when it builds a schema.
    const hintFields = [
        ['read_only_hint', t('override.hintReadOnly')],
        ['destructive_hint', t('override.hintDestructive')],
        ['idempotent_hint', t('override.hintIdempotent')],
        ['open_world_hint', t('override.hintOpenWorld')],
    ];
    const hintRows = hintFields.map(([field, label]) => {
        const current = meta[field];
        return `<div class="hint-grid-row">
            <label class="form-label" for="ov-${field}">${label}</label>
            <select id="ov-${field}" class="input select">
                <option value="" ${current == null ? 'selected' : ''}>${t('override.hintDefault')}</option>
                <option value="true" ${current === true ? 'selected' : ''}>${t('override.hintYes')}</option>
                <option value="false" ${current === false ? 'selected' : ''}>${t('override.hintNo')}</option>
            </select>
        </div>`;
    }).join('');

    const content = `
        <div class="form-group">
            <label class="form-label" for="ov-description">${t('override.description')}</label>
            <textarea id="ov-description" class="input" rows="4"
                style="width:100%;resize:vertical;">${escapeHtml(tool.description || '')}</textarea>
        </div>
        <div class="form-group">
            <label class="form-label" for="ov-title">${t('override.fieldTitle')}</label>
            <input id="ov-title" class="input" style="width:100%;" value="${escapeHtml(currentTitle)}">
        </div>
        <div class="form-group">
            <label class="form-label" for="ov-tags">${t('override.tags')}</label>
            <input id="ov-tags" class="input" style="width:100%;" value="${escapeHtml(tags)}">
        </div>
        <div class="form-group">
            <label class="form-label" for="ov-custom-tags">${t('override.customTags')}</label>
            <input id="ov-custom-tags" class="input" style="width:100%;" value="${escapeHtml(customTags)}">
        </div>
        <div class="form-group">
            <label class="form-label">${t('override.hints')}</label>
            ${hintRows}
            <p class="text-muted" style="font-size: var(--text-small); margin-top: 6px;">${t('override.hintsHint')}</p>
        </div>
    `;

    showModal(t('override.title'), content, async () => {
        const changes = {};
        const description = document.getElementById('ov-description')?.value ?? '';
        if (description !== (tool.description || '')) changes.description = description;

        const tagList = (document.getElementById('ov-tags')?.value || '')
            .split(',').map((value) => value.trim()).filter(Boolean);
        const currentTags = (meta.tags || []).map((tag) => normalizeTagKey(tag));
        if (tagList.slice().sort().join(',') !== currentTags.slice().sort().join(',')) {
            changes.tags = tagList;
        }

        const customList = (document.getElementById('ov-custom-tags')?.value || '')
            .split(',').map((value) => value.trim()).filter(Boolean);
        if (customList.slice().sort().join(',') !== (meta.custom_tags || []).slice().sort().join(',')) {
            changes.custom_tags = customList;
        }

        const newTitle = document.getElementById('ov-title')?.value ?? '';
        if (newTitle !== currentTitle) changes.title = newTitle;

        hintFields.forEach(([field]) => {
            const el = document.getElementById(`ov-${field}`);
            if (!el) return;
            const next = el.value === '' ? null : el.value === 'true';
            if (next !== (meta[field] ?? null)) changes[field] = next;
        });

        if (Object.keys(changes).length === 0) return;
        try {
            await api.overrideTool(name, changes);
            showToast(t('override.saved'), 'success');
            refreshTools();
            showToolDetailModal(name);
        } catch (e) {
            showToast(e.message, 'error');
        }
    });
}

async function restoreToolOverride(name) {
    try {
        await api.restoreOverride(name);
        showToast(t('override.restored'), 'success');
        refreshTools();
        showToolDetailModal(name);
    } catch (e) {
        showToast(e.message, 'error');
    }
}
