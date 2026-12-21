// ============== Source declarations and the tool call tester ==============
// The gateway extension owns the declaration store (edit, test, retry,
// refresh, authorize, remove) and the operator call tester.  Those used to be
// a second set of Sources and Tools tabs.  They now live on the built-in
// Sources cards and in the tool detail modal, and call the extension's routes
// when it is mounted.  Without the extension nothing here renders.

Object.assign(I18N.en, {
    'decl.edit': 'Edit', 'decl.test': 'Test', 'decl.retry': 'Retry',
    'decl.refresh': 'Refresh spec', 'decl.authorize': 'Authorize',
    'decl.remove': 'Remove', 'decl.tools': 'Tools',
    'decl.editTitle': 'Edit source {detail}',
    'decl.group.source': 'Source', 'decl.group.auth': 'Authentication',
    'decl.group.options': 'Options',
    'decl.kind': 'Kind', 'decl.transport': 'Transport',
    'decl.namespace': 'Namespace', 'decl.target': 'Spec or server URL, or class',
    'decl.command': 'Command', 'decl.commandHint': 'Program and arguments, space separated.',
    'decl.auth': 'Authentication', 'decl.authNone': 'None',
    'decl.authBearer': 'Bearer token', 'decl.authHeader': 'Custom header',
    'decl.authHeaderName': 'Header name', 'decl.authToken': 'Token',
    'decl.authTokenHint': 'Write-only. Leave blank to keep the stored value.',
    'decl.secretStored': 'A credential is stored and is never shown.',
    'decl.enabled': 'Enabled', 'decl.clearSecrets': 'Remove the stored credential',
    'decl.save': 'Save changes', 'decl.cancel': 'Cancel',
    'decl.confirmRemove': 'Remove source "{detail}"? Its tools are unregistered.',
    'decl.testOk': 'Connected: {count} tools, server {server}.',
    'decl.testFailed': 'Test failed: {error}',
    'decl.refreshSkipped': 'Spec unchanged; no tools were touched.',
    'decl.refreshed': 'Spec refreshed: {added} added, {removed} removed, {updated} updated, {unchanged} unchanged.',
    'decl.persisted': 'Saved to the config file.',
    'decl.notPersisted': 'Applied, but not saved: {reason}',
    'decl.noTools': 'This source registered no tools.',
    'decl.saved': 'Source saved', 'decl.removed': 'Source removed',
    'call.title': 'Call this tool', 'call.arguments': 'Arguments (JSON)',
    'call.confirm': 'I understand this call runs on the server',
    'call.run': 'Call tool', 'call.running': 'Running\u2026',
    'call.result': 'Result', 'call.error': 'Error',
    'call.duration': 'Duration {ms} ms', 'call.dangerous': 'Dangerous call: {tags}.',
    'call.disabled': 'This tool is disabled.',
});
Object.assign(I18N.zh, {
    'decl.edit': '编辑', 'decl.test': '测试', 'decl.retry': '重试',
    'decl.refresh': '刷新规范', 'decl.authorize': '授权',
    'decl.remove': '移除', 'decl.tools': '工具',
    'decl.editTitle': '编辑来源 {detail}',
    'decl.group.source': '来源', 'decl.group.auth': '认证', 'decl.group.options': '选项',
    'decl.kind': '类型', 'decl.transport': '传输方式',
    'decl.namespace': '命名空间', 'decl.target': '规范或服务地址，或类',
    'decl.command': '命令', 'decl.commandHint': '程序及参数，以空格分隔。',
    'decl.auth': '认证', 'decl.authNone': '无',
    'decl.authBearer': 'Bearer 令牌', 'decl.authHeader': '自定义请求头',
    'decl.authHeaderName': '请求头名称', 'decl.authToken': '令牌',
    'decl.authTokenHint': '只写字段。留空则保留已保存的值。',
    'decl.secretStored': '已保存凭据，且不会显示。',
    'decl.enabled': '启用', 'decl.clearSecrets': '删除已保存的凭据',
    'decl.save': '保存修改', 'decl.cancel': '取消',
    'decl.confirmRemove': '移除来源“{detail}”？其工具将被注销。',
    'decl.testOk': '连接成功：{count} 个工具，服务器 {server}。',
    'decl.testFailed': '测试失败：{error}',
    'decl.refreshSkipped': '规范未变化，未改动任何工具。',
    'decl.refreshed': '规范已刷新：新增 {added}，移除 {removed}，更新 {updated}，未变 {unchanged}。',
    'decl.persisted': '已写入配置文件。',
    'decl.notPersisted': '已生效，但未保存：{reason}',
    'decl.noTools': '此来源未注册任何工具。',
    'decl.saved': '来源已保存', 'decl.removed': '来源已移除',
    'call.title': '调用此工具', 'call.arguments': '参数（JSON）',
    'call.confirm': '我确认此调用会在服务器上执行',
    'call.run': '调用工具', 'call.running': '执行中…',
    'call.result': '结果', 'call.error': '错误',
    'call.duration': '耗时 {ms} 毫秒', 'call.dangerous': '危险调用：{tags}。',
    'call.disabled': '此工具已禁用。',
});

const GW_PREFIX = '/ext/gateway';
let _gatewayProbe = null;
let _gatewayMounted = false;

// True when the gateway extension is mounted.  The answer is cached; the
// manifest does not change while the panel is open.
function gatewayAvailable() {
    if (!_gatewayProbe) {
        _gatewayProbe = api.request('/api/extensions')
            .then((data) => (data.extensions || []).some((ext) => ext.name === 'gateway'))
            .catch(() => false)
            .then((found) => { _gatewayMounted = found; return found; });
    }
    return _gatewayProbe;
}

function gwCall(method, path, body) {
    const options = { method: method.toUpperCase() };
    if (body !== undefined) {
        options.body = JSON.stringify(body);
        options.headers = { 'Content-Type': 'application/json' };
    }
    return api.request(GW_PREFIX + path, options);
}

function declNote(result) {
    if (!result || result.persisted === undefined) return;
    if (result.persisted) showToast(t('decl.persisted'), 'success');
    else showToast(t('decl.notPersisted', { reason: result.persist_error || result.warning || '' }), 'error');
}

// Buttons for one declaration card.  Empty when the extension is absent.
function declarationActions(record, kind) {
    if (!_gatewayMounted || !record.id) return '';
    const id = escapeJsAttr(record.id);
    const btn = (label, fn, cls = 'btn-secondary') =>
        `<button class="btn ${cls} btn-sm" onclick="${fn}('${id}')">${t(label)}</button>`;
    return [
        kind === 'openapi' ? btn('decl.refresh', 'declRefresh') : '',
        record.status === 'failed' ? btn('decl.retry', 'declRetry') : '',
        record.reauth_required ? btn('decl.authorize', 'declAuthorize') : '',
        btn('decl.edit', 'declEdit'),
        btn('decl.test', 'declTest'),
        btn('decl.tools', 'declTools'),
        btn('decl.remove', 'declRemove', 'btn-danger'),
    ].join('');
}

function declField(labelKey, control, hintKey, wide) {
    return `<label class="decl-field${wide ? ' decl-wide' : ''}">
        <span>${t(labelKey)}</span>${control}
        ${hintKey ? `<small class="decl-hint">${t(hintKey)}</small>` : ''}
    </label>`;
}

function declOptions(values, current) {
    return values.map(([value, label]) =>
        `<option value="${value}"${value === current ? ' selected' : ''}>${escapeHtml(label)}</option>`).join('');
}

function declEditorHtml(record) {
    const declaration = record.declaration || {};
    const type = declaration.type || declaration.kind || 'openapi';
    const transport = declaration.transport || 'streamable-http';
    const command = Array.isArray(declaration.command)
        ? declaration.command.join(' ') : (declaration.command || '');
    const target = declaration.url || declaration.class_path || declaration.class || '';
    const hasSecret = (declaration.secret_fields || []).length > 0;
    return `<form class="decl-form" id="decl-form" onsubmit="declSave(event, '${escapeJsAttr(record.id)}')">
        <div class="decl-group">
            <h5 class="decl-group-title">${t('decl.group.source')}</h5>
            ${declField('decl.kind', `<select class="input select" name="type">${declOptions([['openapi', 'OpenAPI'], ['mcp', 'MCP'], ['python', 'Python']], type)}</select>`)}
            ${declField('decl.transport', `<select class="input select" name="transport">${declOptions([['streamable-http', 'streamable-http'], ['sse', 'sse'], ['stdio', 'stdio']], transport)}</select>`)}
            ${declField('decl.namespace', `<input class="input" name="namespace" autocomplete="off" value="${escapeHtml(declaration.namespace || '')}">`)}
            ${declField('decl.target', `<input class="input" name="target" autocomplete="off" value="${escapeHtml(target)}">`, null, true)}
            ${declField('decl.command', `<input class="input" name="command" autocomplete="off" value="${escapeHtml(command)}">`, 'decl.commandHint', true)}
        </div>
        <div class="decl-group">
            <h5 class="decl-group-title">${t('decl.group.auth')}</h5>
            ${declField('decl.auth', `<select class="input select" name="auth_type">${declOptions([['none', t('decl.authNone')], ['bearer', t('decl.authBearer')], ['header', t('decl.authHeader')]], 'none')}</select>`)}
            ${declField('decl.authHeaderName', '<input class="input" name="auth_header" autocomplete="off" value="X-API-Key">')}
            ${declField('decl.authToken', '<input class="input" type="password" name="auth_token" autocomplete="new-password">', 'decl.authTokenHint')}
            ${hasSecret ? `<p class="decl-hint decl-wide">${t('decl.secretStored')}</p>` : ''}
        </div>
        <div class="decl-group">
            <h5 class="decl-group-title">${t('decl.group.options')}</h5>
            <div class="decl-checks">
                <label class="decl-check"><input type="checkbox" name="enabled"${declaration.enabled === false ? '' : ' checked'}><span>${t('decl.enabled')}</span></label>
                <label class="decl-check"><input type="checkbox" name="clear_secrets"><span>${t('decl.clearSecrets')}</span></label>
            </div>
        </div>
        <div class="decl-actions">
            <button class="btn btn-primary btn-sm" type="submit">${t('decl.save')}</button>
            <button class="btn btn-secondary btn-sm" type="button" onclick="declTestForm()">${t('decl.test')}</button>
            <button class="btn btn-secondary btn-sm" type="button" onclick="closeDetailModal()">${t('decl.cancel')}</button>
        </div>
        <div id="decl-note"></div>
    </form>`;
}

function declPayload(form) {
    const data = new FormData(form);
    const type = String(data.get('type') || 'openapi');
    const payload = { type, enabled: data.get('enabled') === 'on' };
    const namespace = String(data.get('namespace') || '').trim();
    const target = String(data.get('target') || '').trim();
    if (namespace) payload.namespace = namespace;
    if (type === 'openapi') payload.url = target;
    else if (type === 'python') payload.class = target;
    else {
        const transport = String(data.get('transport') || 'streamable-http');
        payload.transport = transport;
        if (transport === 'stdio') {
            const command = String(data.get('command') || '').trim();
            if (command) payload.command = command.split(/\s+/);
        } else {
            payload.url = target;
        }
        const token = String(data.get('auth_token') || '').trim();
        if (token) {
            const authType = String(data.get('auth_type') || 'bearer');
            payload.auth = { type: authType === 'header' ? 'header' : 'bearer', token };
            const headerName = String(data.get('auth_header') || '').trim();
            if (authType === 'header' && headerName) payload.auth.header_name = headerName;
        }
    }
    if (data.get('clear_secrets') === 'on' && !payload.auth) payload.clear_secrets = true;
    return payload;
}

function declShowDialog(title, html) {
    _detailRenderToken += 1;
    const titleEl = document.getElementById('detail-title');
    titleEl.textContent = title;
    titleEl.title = title;
    const actions = document.getElementById('detail-actions');
    if (actions) actions.innerHTML = '';
    document.getElementById('detail-body').innerHTML = html;
    document.getElementById('detail-overlay').classList.add('active');
}

function declTestNote(test) {
    if (!test) return '';
    if (!test.ok) {
        return `<div class="decl-note text-error">${escapeHtml(t('decl.testFailed', { error: test.error || '' }))}</div>`;
    }
    const server = [test.server_name, test.server_version].filter(Boolean).join(' ');
    return `<div class="decl-note text-success">${escapeHtml(t('decl.testOk', { count: test.tool_count ?? 0, server: server || '-' }))}</div>`;
}

async function declEdit(id) {
    try {
        const data = await gwCall('get', '/sources/' + encodeURIComponent(id));
        const record = data.source || {};
        record.id = record.id || id;
        declShowDialog(t('decl.editTitle', { detail: record.detail || id }), declEditorHtml(record));
    } catch (e) {
        showToast(e.message, 'error');
    }
}

async function declSave(event, id) {
    event.preventDefault();
    const note = document.getElementById('decl-note');
    try {
        const result = await gwCall('put', '/sources/' + encodeURIComponent(id), declPayload(event.currentTarget));
        closeDetailModal();
        showToast(t('decl.saved'), 'success');
        declNote(result);
        refreshSources();
        if (typeof refreshTools === 'function') refreshTools();
    } catch (e) {
        if (note) note.innerHTML = `<div class="decl-note text-error">${escapeHtml(e.message)}</div>`;
    }
}

async function declTestForm() {
    const form = document.getElementById('decl-form');
    const note = document.getElementById('decl-note');
    if (!form || !note) return;
    try {
        const data = await gwCall('post', '/sources/test', declPayload(form));
        note.innerHTML = declTestNote(data.test);
    } catch (e) {
        note.innerHTML = `<div class="decl-note text-error">${escapeHtml(e.message)}</div>`;
    }
}

async function declTest(id) {
    try {
        const data = await gwCall('post', '/sources/' + encodeURIComponent(id) + '/test');
        const test = data.test || {};
        if (test.ok) {
            const server = [test.server_name, test.server_version].filter(Boolean).join(' ');
            showToast(t('decl.testOk', { count: test.tool_count ?? 0, server: server || '-' }), 'success');
        } else {
            showToast(t('decl.testFailed', { error: test.error || '' }), 'error');
        }
    } catch (e) {
        showToast(e.message, 'error');
    }
}

async function declRetry(id) {
    try {
        await gwCall('post', '/sources/' + encodeURIComponent(id) + '/retry');
        refreshSources();
    } catch (e) {
        showToast(e.message, 'error');
    }
}

async function declRefresh(id) {
    try {
        const data = await gwCall('post', '/sources/' + encodeURIComponent(id) + '/refresh');
        const result = data.refresh || {};
        showToast(result.skipped ? t('decl.refreshSkipped') : t('decl.refreshed', {
            added: (result.added || []).length,
            removed: (result.removed || []).length,
            updated: (result.updated || []).length,
            unchanged: result.unchanged || 0,
        }), 'success');
        refreshSources();
    } catch (e) {
        showToast(e.message, 'error');
    }
}

async function declAuthorize(id) {
    try {
        const redirect = new URL(API_BASE + GW_PREFIX + '/oauth/callback', window.location.href).href;
        const data = await gwCall('post', '/sources/' + encodeURIComponent(id) + '/authorize', { redirect_uri: redirect });
        const url = data.authorization && data.authorization.authorization_url;
        if (url) window.location.assign(url);
    } catch (e) {
        showToast(e.message, 'error');
    }
}

function declRemove(id) {
    const card = _sourcesCache && (_sourcesCache.declarations || []).find((r) => r.id === id);
    const detail = (card && card.detail) || id;
    showConfirm(t('decl.remove'), t('decl.confirmRemove', { detail }), async () => {
        try {
            const result = await gwCall('delete', '/sources/' + encodeURIComponent(id));
            showToast(t('decl.removed'), 'success');
            declNote(result);
            refreshSources();
            if (typeof refreshTools === 'function') refreshTools();
        } catch (e) {
            showToast(e.message, 'error');
        }
    }, 'danger');
}

async function declTools(id) {
    try {
        const data = await gwCall('get', '/sources/' + encodeURIComponent(id) + '/tools');
        const tools = data.tools || [];
        const body = tools.length === 0
            ? `<p class="text-muted">${t('decl.noTools')}</p>`
            : `<div class="table-container"><table><tbody>${tools.map((tool) => `<tr>
                <td><button type="button" class="source-tool-chip" onclick="showToolDetailModal('${escapeJsAttr(tool.name)}')">${escapeHtml(tool.name)}</button></td>
                <td class="text-muted">${escapeHtml(tool.description || '')}</td></tr>`).join('')}</tbody></table></div>`;
        declShowDialog(t('decl.tools'), body);
    } catch (e) {
        showToast(e.message, 'error');
    }
}

// ---- Tool call tester (appended to the tool detail modal) --------------

function schemaSkeleton(schema) {
    const properties = (schema && schema.properties) || {};
    const skeleton = {};
    for (const [name, spec] of Object.entries(properties)) {
        const type = Array.isArray(spec.type) ? spec.type[0] : spec.type;
        if (Array.isArray(spec.enum) && spec.enum.length) skeleton[name] = spec.enum[0];
        else if (type === 'number' || type === 'integer') skeleton[name] = 0;
        else if (type === 'boolean') skeleton[name] = false;
        else if (type === 'array') skeleton[name] = [];
        else if (type === 'object') skeleton[name] = {};
        else skeleton[name] = '';
    }
    return skeleton;
}

async function appendToolCallSection(toolName, token) {
    if (!(await gatewayAvailable())) return;
    let detail;
    try {
        const data = await gwCall('get', '/tools/' + encodeURIComponent(toolName));
        detail = data.tool || data;
    } catch (e) {
        return;
    }
    // The dialog may have been closed or reused while the request ran.
    if (token !== _detailRenderToken || document.getElementById('call-run')) return;
    const body = document.getElementById('detail-body');
    if (!body || !detail || !detail.input_schema) return;
    const dangerous = (detail.dangerous_tags || []);
    const skeleton = JSON.stringify(schemaSkeleton(detail.input_schema), null, 2);
    const off = detail.enabled === false ? ' disabled' : '';
    const section = document.createElement('div');
    section.className = 'detail-section decl-call';
    section.innerHTML = `
        <div class="detail-section-title">${t('call.title')}</div>
        ${dangerous.length ? `<p class="text-warning">${escapeHtml(t('call.dangerous', { tags: dangerous.join(', ') }))}</p>` : ''}
        ${off ? `<p class="text-muted">${t('call.disabled')}</p>` : ''}
        <label class="decl-field decl-wide"><span>${t('call.arguments')}</span>
            <textarea class="input" id="call-args" rows="6" spellcheck="false">${escapeHtml(skeleton)}</textarea></label>
        <label class="decl-check"><input type="checkbox" id="call-confirm"${off}><span>${t('call.confirm')}</span></label>
        <div class="decl-actions"><button class="btn btn-primary btn-sm" id="call-run"${off}
            onclick="runToolCall('${escapeJsAttr(toolName)}')">${t('call.run')}</button></div>
        <div id="call-result"></div>`;
    body.appendChild(section);
}

async function runToolCall(toolName) {
    const result = document.getElementById('call-result');
    const run = document.getElementById('call-run');
    if (!document.getElementById('call-confirm').checked) return;
    let args;
    try {
        args = JSON.parse(document.getElementById('call-args').value || '{}');
    } catch (e) {
        result.innerHTML = `<div class="decl-note text-error">${escapeHtml(e.message)}</div>`;
        return;
    }
    run.disabled = true;
    run.textContent = t('call.running');
    try {
        const data = await gwCall('post', '/tools/' + encodeURIComponent(toolName) + '/call', { arguments: args, confirm: true });
        const call = data.call || {};
        const duration = `<p class="decl-hint">${escapeHtml(t('call.duration', { ms: Number(call.duration_ms || 0).toFixed(2) }))}</p>`;
        result.innerHTML = call.ok === false
            ? `<div class="decl-note text-error">${escapeHtml(t('call.error') + ': ' + (call.error || ''))}</div>${duration}`
            : `<h5>${t('call.result')}</h5><pre>${escapeHtml(JSON.stringify(call.result, null, 2))}</pre>${duration}`;
    } catch (e) {
        result.innerHTML = `<div class="decl-note text-error">${escapeHtml(e.message)}</div>`;
    } finally {
        run.disabled = false;
        run.textContent = t('call.run');
    }
}
