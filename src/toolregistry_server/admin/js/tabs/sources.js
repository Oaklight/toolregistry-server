// ============== Sources ==============
// Filters act on the last response, so changing one does not re-fetch the
// list.  `gotoSources` is how the Tools panel opens this tab on the row that
// was clicked.
let _sourcesCache = { sources: [], declarations: [], configWritable: null };

function sourceFilterValue(id) {
    const el = document.getElementById(id);
    return el ? el.value : '';
}

function sourceFilters() {
    return {
        search: (sourceFilterValue('source-search') || '').trim().toLowerCase(),
        namespace: sourceFilterValue('source-namespace-filter'),
        kind: sourceFilterValue('source-kind-filter'),
        status: sourceFilterValue('source-status-filter'),
    };
}

function hasSourceFilters(filters) {
    return Boolean(filters.search || filters.namespace || filters.kind || filters.status);
}

function filterSources() {
    renderSources(_sourcesCache.sources, _sourcesCache.declarations, _sourcesCache.configWritable);
}

function clearSourceFilters() {
    ['source-search', 'source-namespace-filter', 'source-kind-filter', 'source-status-filter']
        .forEach((id) => {
            const el = document.getElementById(id);
            if (el) el.value = '';
        });
    filterSources();
}

function gotoSources(filters = {}) {
    // switchTab refreshes in the background; filter now so a cached list
    // already shows the requested row, then again when the refresh lands.
    switchTab('sources');
    setFilterValue('source-namespace-filter', filters.namespace, true);
    setFilterValue('source-kind-filter', filters.kind, true);
    setFilterValue('source-status-filter', filters.status, true);
    const search = document.getElementById('source-search');
    if (search) search.value = filters.search || '';
    filterSources();
}

function focusSources(type) {
    gotoSources({ kind: type || '' });
}

function updateSourceFilterOptions({ sources, declarations }) {
    const namespaces = new Set();
    declarations.forEach((record) => namespaces.add(record.namespace || 'default'));
    sources.forEach((src) => namespaces.add(src.namespace || 'default'));

    const select = document.getElementById('source-namespace-filter');
    if (!select) return;
    const current = select.value;
    const sorted = [...namespaces].sort((a, b) => {
        if (a === 'default') return -1;
        if (b === 'default') return 1;
        return a.localeCompare(b);
    });
    select.innerHTML = `<option value="">${t('filter.allNamespaces')}</option>` +
        sorted.map((ns) => `<option value="${escapeHtml(ns)}">${escapeHtml(ns)}</option>`).join('');
    if ([...select.options].some((option) => option.value === current)) {
        select.value = current;
    }

    const kinds = new Set();
    declarations.forEach((record) => kinds.add(displayKind(record)));
    sources.forEach((src) => kinds.add(src.type));
    fillSourceKindSelect(
        'source-kind-filter',
        'filter.allKinds',
        [...kinds],
        sourceFilterValue('source-kind-filter'),
    );
}

// A declaration records the names it produced when it was applied.  An MCP
// source can connect after that pass, so its tools reach the registry while
// the recorded list stays empty.  Fill the gap from the live tool listing,
// matching namespace and the redacted source detail.
function reconcileDeclarations(records, tools) {
    if (!tools.length) return records;
    return records.map((record) => {
        const namespace = record.namespace || '';
        const detail = record.detail || '';
        let matched = tools.filter((tool) =>
            (tool.namespace || '') === namespace && (tool.source_detail || '') === detail);
        if (matched.length === 0 && (record.names || []).length === 0) {
            // Older registry payloads omit source_detail; only fall back when
            // this declaration is the sole one for the namespace.
            const siblings = records.filter((r) => (r.namespace || '') === namespace);
            if (siblings.length === 1) {
                matched = tools.filter((tool) => (tool.namespace || '') === namespace);
            }
        }
        const names = new Set(record.names || []);
        const added = matched.filter((tool) => !names.has(tool.name));
        if (added.length === 0) return record;
        added.forEach((tool) => names.add(tool.name));
        const counts = record.tool_count || {};
        const enabled = (counts.enabled || 0)
            + added.filter((tool) => tool.enabled).length;
        return {
            ...record,
            names: [...names].sort(),
            tool_count: { enabled, total: names.size },
        };
    });
}

async function refreshSources() {
    try {
        await gatewayAvailable();
        const [data, toolsData] = await Promise.all([
            api.getSources(),
            api.getTools().catch(() => ({ tools: [] })),
        ]);
        _sourcesCache = {
            sources: data.sources || [],
            declarations: reconcileDeclarations(
                data.source_status || [], toolsData.tools || []),
            configWritable: data.config_writable,
        };
        updateSourceFilterOptions(_sourcesCache);
        filterSources();
    } catch (e) {
        document.getElementById('sources-body').innerHTML =
            `<div class="empty-state"><div class="text-error">${escapeHtml(e.message)}</div></div>`;
    }
    // The response told the API client whether this panel requires a token;
    // the register form uses that to explain why a local command is refused.
    if (typeof updateStdioHint === 'function') updateStdioHint();
}

function renderSources(sources, declarations = [], configWritable) {
    const body = document.getElementById('sources-body');

    // A server that owns a source manager is the authority: the page shows
    // its declarations (config plane).  Aggregated cards are the fallback for
    // a bare registry that has no declarations to show.
    if (Array.isArray(declarations) && declarations.length > 0) {
        renderDeclarations(body, declarations, configWritable);
        return;
    }
    renderAggregated(body, sources);
}

// The registry calls a built-in source ``native``; the declaration says
// ``python``.  One vocabulary at the boundary keeps the badge, the Tools
// filter and the Sources filter in agreement.
function displayKind(record) {
    const kind = record.kind || record.type || 'native';
    return kind === 'python' ? 'native' : kind;
}

function declarationStatus(record) {
    const status = record.status || '';
    if (status === 'applied') return { cls: 'badge-allow', label: t('source.statusApplied') };
    if (status === 'failed') return { cls: 'badge-deny', label: t('source.statusFailed') };
    if (status === 'excluded') return { cls: 'badge-neutral', label: t('source.statusExcluded') };
    return { cls: 'badge-neutral', label: status || '—' };
}

function sourceSearchText(parts) {
    return parts.filter(Boolean).join(' ').toLowerCase();
}

function matchesSourceFilters(record, filters) {
    if (filters.namespace && (record.namespace || 'default') !== filters.namespace) return false;
    if (filters.kind && record.kind !== filters.kind) return false;
    if (filters.status && record.status !== filters.status) return false;
    if (filters.search && !record.searchText.includes(filters.search)) return false;
    return true;
}

function sourcesEmptyHtml(filters) {
    const filtered = hasSourceFilters(filters);
    return `<div class="empty-state">
        <div class="empty-state-icon">${filtered ? t('source.noneMatch') : t('empty.sources')}</div>
        <div class="empty-state-text">${filtered ? t('source.noneMatchHint') : t('empty.sourcesHint')}</div>
        ${filtered ? `<button class="btn btn-secondary btn-sm" style="margin-top:12px;" onclick="clearSourceFilters()">${t('btn.clearFilters')}</button>` : ''}
    </div>`;
}

function renderDeclarations(body, records, configWritable) {
    const filters = sourceFilters();
    const visible = records.filter((record) => matchesSourceFilters({
        namespace: record.namespace || 'default',
        kind: displayKind(record),
        status: record.status || '',
        searchText: sourceSearchText([
            record.namespace || 'default',
            record.id,
            record.detail,
            displayKind(record),
            ...(record.names || []),
        ]),
    }, filters));

    const persist = configWritable === false
        ? `<div class="source-focus" style="margin-bottom:12px;">${t('source.persistOff')}</div>`
        : (configWritable ? `<div class="source-focus" style="margin-bottom:12px;">${t('source.persistOn')}</div>` : '');

    if (visible.length === 0) {
        body.innerHTML = persist + sourcesEmptyHtml(filters);
        return;
    }

    const rows = visible.map((record) => {
        const status = declarationStatus(record);
        const counts = record.tool_count || {};
        const kind = displayKind(record);
        const namespace = record.namespace || '';
        const enabled = (counts.enabled || 0) > 0;
        const toggle = namespace
            ? `<label class="toggle-switch toggle-ns"
                      title="${enabled ? t('ns.disable') : t('ns.enable')}"
                      data-i18n-title="${enabled ? 'ns.disable' : 'ns.enable'}">
                   <input type="checkbox" ${enabled ? 'checked' : ''}
                          onchange="toggleSource(this, '${escapeJsAttr(namespace)}')">
                   <span class="toggle-slider"></span>
               </label>`
            : '';
        const showTools = namespace
            ? `<button class="btn btn-secondary btn-sm"
                       onclick="gotoTools({ source: '${escapeJsAttr(kind)}', namespace: '${escapeJsAttr(namespace)}' })">
                   ${t('source.showTools', { count: counts.total || 0 })}
               </button>`
            : '';
        const toolChips = (record.names || []).slice(0, 12).map((name) => {
            const short = namespace && name.startsWith(namespace + '-')
                ? name.slice(namespace.length + 1) : name;
            return `<button type="button" class="source-tool-chip"
                            title="${escapeHtml(name)}"
                            onclick="showToolDetailModal('${escapeJsAttr(name)}')">${escapeHtml(short)}</button>`;
        }).join('');
        return `
        <div class="source-card">
            <div class="source-card-header">
                ${renderSourceBadge(kind)}
                ${namespace
                    ? `<button type="button" class="ns-link source-title" onclick="gotoTools({ source: '${escapeJsAttr(kind)}', namespace: '${escapeJsAttr(namespace)}' })" title="${t('ns.showTools')}">${escapeHtml(namespace)}</button>`
                    : `<span class="source-title">${t('source.noNamespace')}</span>`}
                <span class="badge ${status.cls}">${escapeHtml(status.label)}</span>
                <span class="text-muted" style="margin-left:auto;font-size:var(--text-small);">
                    ${counts.total !== undefined ? t('source.toolsEnabled', { enabled: counts.enabled || 0, total: counts.total }) : ''}
                </span>
                ${toggle}
            </div>
            ${record.detail ? `<div class="source-detail">${escapeHtml(record.detail)}<span class="source-id" title="${t('source.declarationId')}" data-i18n-title="source.declarationId">${escapeHtml(record.id || '')}</span></div>` : ''}
            ${record.last_error ? `<div class="source-detail text-error">${t('source.lastError')}: ${escapeHtml(record.last_error)}</div>` : ''}
            ${toolChips ? `<div class="source-tools-list">${toolChips}</div>` : ''}
            <div class="source-card-actions">
                ${showTools}
                <button class="btn btn-secondary btn-sm"
                        data-kind="${escapeHtml(kind)}"
                        data-detail="${escapeHtml(record.detail || '')}"
                        data-namespace="${escapeHtml(namespace)}"
                        onclick="openRegisterFromSource(this)">${t('source.registerMore')}</button>
                ${declarationActions(record, kind)}
            </div>
        </div>`;
    }).join('');

    body.innerHTML = persist + rows;
}

function renderAggregated(body, sources) {
    const filters = sourceFilters();
    if (sources.length === 0) {
        body.innerHTML = sourcesEmptyHtml(filters);
        return;
    }

    const visible = sources.filter((src) => {
        const enabled = (src.enabled_count || 0) > 0;
        return matchesSourceFilters({
            namespace: src.namespace || 'default',
            kind: src.type,
            // The aggregated view has no declared status; "applied" means
            // the namespace still has tools switched on.
            status: enabled ? 'applied' : 'excluded',
            searchText: sourceSearchText([
                src.namespace || 'default',
                src.type,
                src.detail,
                ...(src.tools || []),
            ]),
        }, filters);
    });

    if (visible.length === 0) {
        body.innerHTML = sourcesEmptyHtml(filters);
        return;
    }

    body.innerHTML = visible.map(src => {
        const toolChips = src.tools.map(tn => {
            let short = tn;
            if (src.namespace && src.namespace !== 'default') {
                for (const sep of ['-', '.']) {
                    const prefix = src.namespace + sep;
                    if (tn.startsWith(prefix)) {
                        short = tn.slice(prefix.length);
                        break;
                    }
                }
            }
            return `<button type="button" class="source-tool-chip" title="${escapeHtml(tn)}" onclick="showToolDetailModal('${escapeJsAttr(tn)}')">${escapeHtml(short)}</button>`;
        }).join('');
        return `
        <div class="source-card">
            <div class="source-card-header">
                ${renderSourceBadge(src.type)}
                <button type="button" class="ns-link" onclick="gotoTools({ namespace: '${escapeJsAttr(src.namespace)}' })" title="${t('ns.showTools')}">${escapeHtml(src.namespace)}</button>
                <span class="text-muted" style="font-size: var(--text-small); margin-left: auto;">${src.enabled_count}/${src.tool_count} ${t('stat.enabled').toLowerCase()}</span>
                <label class="toggle-switch toggle-ns" title="${src.enabled_count > 0 ? t('ns.disable') : t('ns.enable')}" data-i18n-title="${src.enabled_count > 0 ? 'ns.disable' : 'ns.enable'}"><input type="checkbox" ${src.enabled_count > 0 ? 'checked' : ''} onchange="toggleSource(this, '${escapeJsAttr(src.namespace)}')"><span class="toggle-slider"></span></label>
            </div>
            ${src.detail ? `<div class="source-detail">${escapeHtml(src.detail)}</div>` : ''}
            <div class="source-tools-list">${toolChips}</div>
            <div class="source-card-actions">
                <button class="btn btn-secondary btn-sm"
                        data-source="${escapeHtml(src.type)}"
                        data-namespace="${escapeHtml(src.namespace)}"
                        onclick="showToolsFromSourceButton(this)">${t('source.showTools', { count: src.tool_count })}</button>
                <button class="btn btn-secondary btn-sm"
                        data-kind="${escapeHtml(src.type)}"
                        data-detail="${escapeHtml(src.detail || '')}"
                        data-namespace="${escapeHtml(src.namespace)}"
                        onclick="openRegisterFromSource(this)">${t('source.registerMore')}</button>
            </div>
        </div>`;
    }).join('');
}

function showToolsFromSourceButton(button) {
    const namespace = button.dataset.namespace || '';
    gotoTools({
        source: button.dataset.source || '',
        namespace: namespace === 'default' ? '' : namespace,
    });
}

async function toggleSource(el, ns) {
    try {
        if (el.checked) await api.enableNamespace(ns);
        else await api.disableNamespace(ns, '');
        refreshSources();
        if (typeof refreshToolsView === 'function') refreshToolsView();
        else if (typeof refreshTools === 'function') refreshTools();
    } catch (e) {
        el.checked = !el.checked;
        if (typeof showToast === 'function') showToast(e.message, 'error');
    }
}
