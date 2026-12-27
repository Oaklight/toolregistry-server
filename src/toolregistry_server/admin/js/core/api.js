// ============== API Client ==============
// A 401 opens the sign-in view (js/core/auth.js) once for every request that
// arrives while it is up; a rejected token gets exactly one retry.
class AdminAPI {
    constructor(baseUrl, token) {
        this.baseUrl = baseUrl;
        this.token = token;
        // Whether the server demands credentials.  ``null`` until a response
        // says so: a request that succeeds without a token proves the panel
        // is unauthenticated, a 401 proves it is protected.
        this.authRequired = null;
    }

    getHeaders() {
        const headers = { 'Content-Type': 'application/json' };
        if (this.token) {
            headers['Authorization'] = 'Bearer ' + this.token;
        }
        return headers;
    }

    async request(path, options = {}, authRetried = false) {
        const requestToken = this.token;
        const sentToken = !!this.token;
        // Build headers per attempt and let the current token win:
        // spreading the caller's headers last would re-send the token
        // the server just rejected.  The caller's options are not
        // mutated, so the retry below starts from the same shape.
        const requestOptions = {
            ...options,
            headers: { ...options.headers, ...this.getHeaders() },
        };
        try {
            const response = await fetch(this.baseUrl + path, requestOptions);
            if (response.status === 429) {
                // The server refuses before comparing the credential, so
                // retrying now cannot help.  Show the reason on the sign-in
                // view instead of reporting it inside the panel.
                const payload = await this.errorPayload(response);
                showAuthScreen(payload.message);
                throw this.httpError(payload.message, response, payload.data);
            }
            if (response.status === 401) {
                this.authRequired = true;
                // A stored or freshly entered token that still gets 401
                // is final: never loop the sign-in view forever on a typo.
                if (authRetried) {
                    showAuthScreen(t('auth.invalid'));
                    throw this.httpError(t('error.unauthorized'), response);
                }
                // Another request may have obtained a token while this
                // one was in flight; reuse it instead of asking again.
                let token = this.token;
                if (!token || token === requestToken) {
                    token = await promptForAdminToken('');
                    if (!token) throw new Error(t('error.unauthorized'));
                    // Keep the bearer token in memory only.  The server
                    // issues an HttpOnly session cookie on the first
                    // authenticated response, so a reload still
                    // authenticates while page script (and an XSS) cannot
                    // read the long-lived value from storage.
                    this.token = token;
                    AUTH_TOKEN = token;
                }
                return this.request(path, options, true);
            }
            if (response.ok && !sentToken) this.authRequired = false;
            if (!response.ok) {
                const payload = await this.errorPayload(response);
                throw this.httpError(payload.message, response, payload.data);
            }
            // A successful call proves the credential was accepted: take the
            // sign-in view down even when another in-flight request was the
            // one that obtained the token.
            completeAuth();
            return await response.json();
        } catch (error) {
            if (error.name === 'TypeError') {
                updateConnectionStatus(false);
                throw new Error(t('error.connectionFailed'));
            }
            throw error;
        }
    }

    // The status travels with the error: an extension has to tell "this
    // feature is not configured" (503) from a failed request, and the message
    // text is not a contract it can branch on.  The parsed JSON error body is
    // kept on ``data`` so consumers can render actionable ``hint``/``details``
    // and the lifecycle adapter's ``committed`` flag.
    httpError(message, response, data = null) {
        const error = new Error(message);
        if (response) error.status = response.status;
        if (data && typeof data === 'object') {
            error.data = data;
            error.code = data.error || null;
            error.hint = data.hint || null;
            error.details = data.details || null;
            error.committed = data.committed === true;
            error.revision_id = data.revision_id ?? null;
        }
        return error;
    }

    async errorPayload(response) {
        // The server answers its own errors with JSON (403, 415, 400 ...),
        // but a proxy may return an HTML page.  Show the server's message
        // when there is one and fall back to the status line, rather than
        // surfacing a JSON parse error in place of the reason.
        let data = null;
        try {
            const parsed = await response.json();
            if (parsed && typeof parsed === 'object') data = parsed;
            if (data && data.message) return { message: data.message, data };
        } catch (e) {
            // Not a JSON body; use the status line below.
        }
        const message = `${response.status} ${response.statusText || ''}`.trim()
            || t('error.requestFailed');
        return { message, data };
    }

    async errorMessage(response) {
        return (await this.errorPayload(response)).message;
    }

    async getTools() {
        return this.request('/api/tools');
    }

    async getTool(name) {
        return this.request('/api/tools/' + encodeURIComponent(name));
    }

    async enableTool(name) {
        return this.request('/api/tools/' + encodeURIComponent(name) + '/enable', { method: 'POST' });
    }

    async disableTool(name, reason = '') {
        return this.request('/api/tools/' + encodeURIComponent(name) + '/disable', {
            method: 'POST',
            body: JSON.stringify({ reason })
        });
    }

    async getNamespaces() {
        return this.request('/api/namespaces');
    }

    async enableNamespace(ns) {
        return this.request('/api/namespaces/' + encodeURIComponent(ns) + '/enable', { method: 'POST' });
    }

    async disableNamespace(ns, reason = '') {
        return this.request('/api/namespaces/' + encodeURIComponent(ns) + '/disable', {
            method: 'POST',
            body: JSON.stringify({ reason })
        });
    }

    async updateToolMetadata(name, metadata) {
        return this.request('/api/tools/' + encodeURIComponent(name) + '/metadata', {
            method: 'PATCH',
            body: JSON.stringify(metadata)
        });
    }

    async updateNamespaceMetadata(ns, metadata) {
        return this.request('/api/namespaces/' + encodeURIComponent(ns) + '/metadata', {
            method: 'PATCH',
            body: JSON.stringify(metadata)
        });
    }

    async getLogs(params = {}) {
        const query = new URLSearchParams();
        if (params.limit) query.set('limit', params.limit);
        if (params.tool_name) query.set('tool_name', params.tool_name);
        if (params.status) query.set('status', params.status);
        ['outcome', 'has_warnings', 'key_id', 'key_label', 'since', 'until'].forEach((name) => {
            if (params[name]) query.set(name, params[name]);
        });
        const queryStr = query.toString();
        return this.request('/api/logs' + (queryStr ? '?' + queryStr : ''));
    }

    async getLogStats(params = {}) {
        const query = new URLSearchParams();
        ['tool_name', 'status', 'outcome', 'has_warnings', 'key_id', 'key_label', 'since', 'until'].forEach((name) => {
            if (params[name]) query.set(name, params[name]);
        });
        const queryStr = query.toString();
        return this.request('/api/logs/stats' + (queryStr ? '?' + queryStr : ''));
    }

    async clearLogs() {
        return this.request('/api/logs', { method: 'DELETE' });
    }

    async exportState() {
        return this.request('/api/state');
    }

    async importState(state) {
        return this.request('/api/state', {
            method: 'POST',
            body: JSON.stringify(state)
        });
    }

    async getPermissions() {
        return this.request('/api/permissions');
    }

    async getSources() {
        return this.request('/api/sources');
    }

    async getSkills() {
        return this.request('/api/skills');
    }

    async getSkill(name) {
        return this.request('/api/skills/' + encodeURIComponent(name));
    }

    async activateSkill(name, options = {}) {
        return this.request(
            '/api/skills/' + encodeURIComponent(name) + '/activate',
            { method: 'POST', body: JSON.stringify(options) }
        );
    }

    async getSkillResource(name, path, maxBytes) {
        const query = maxBytes ? '?max_bytes=' + encodeURIComponent(maxBytes) : '';
        return this.request(
            '/api/skills/' + encodeURIComponent(name)
            + '/resources/' + encodeURIComponent(path) + query
        );
    }

    async previewSource(payload) {
        return this.request('/api/sources/preview', {
            method: 'POST',
            body: JSON.stringify(payload),
        });
    }

    async registerSource(payload) {
        return this.request('/api/sources/register', {
            method: 'POST',
            body: JSON.stringify(payload),
        });
    }

    async getDiscovery() {
        return this.request('/api/discovery');
    }

    async enableDiscovery() {
        return this.request('/api/discovery/enable', { method: 'POST' });
    }

    async disableDiscovery() {
        return this.request('/api/discovery/disable', { method: 'POST' });
    }

    async setDiscoveryMode(mode) {
        return this.request('/api/discovery/mode', {
            method: 'POST',
            body: JSON.stringify({ mode })
        });
    }

    async listOverrides() {
        return this.request('/api/overrides');
    }

    async overrideTool(name, changes) {
        return this.request('/api/tools/' + encodeURIComponent(name) + '/override', {
            method: 'POST',
            body: JSON.stringify(changes),
        });
    }

    async restoreOverride(name) {
        return this.request('/api/tools/' + encodeURIComponent(name) + '/override', {
            method: 'DELETE',
        });
    }

    async getConfig() {
        return this.request('/api/config');
    }

    async updateConfig(data) {
        return this.request('/api/config', {
            method: 'PUT',
            body: JSON.stringify(data)
        });
    }

    async getEnvironments() {
        return this.request('/api/environments');
    }

    async getEnvironment(name) {
        return this.request('/api/environments/' + encodeURIComponent(name));
    }

    async getEnvironmentGeneration(name, generation) {
        return this.request(
            '/api/environments/' + encodeURIComponent(name)
            + '/generations/' + encodeURIComponent(generation)
        );
    }

    async getEnvironmentDrain(name, generation, wait) {
        const hasWait = wait !== undefined && wait !== null && wait !== '';
        const query = hasWait ? '?wait=' + encodeURIComponent(wait) : '';
        return this.request(
            '/api/environments/' + encodeURIComponent(name)
            + '/generations/' + encodeURIComponent(generation) + '/drain' + query
        );
    }

    async getEnvironmentRevisions() {
        return this.request('/api/environments/revisions');
    }

    async getEnvironmentRevision(revisionId) {
        return this.request('/api/environments/revisions/' + encodeURIComponent(revisionId));
    }

    async getEnvironmentRecovery() {
        return this.request('/api/environments/recovery');
    }

    async stageEnvironment(payload) {
        return this.request('/api/environments/stage', {
            method: 'POST',
            body: JSON.stringify(payload),
        });
    }

    async commitEnvironment(name, payload) {
        return this.request('/api/environments/' + encodeURIComponent(name) + '/commit', {
            method: 'POST',
            body: JSON.stringify(payload),
        });
    }

    async upgradeEnvironment(name, payload) {
        return this.request('/api/environments/' + encodeURIComponent(name) + '/upgrade', {
            method: 'POST',
            body: JSON.stringify(payload),
        });
    }

    async rollbackEnvironment(name, payload) {
        return this.request('/api/environments/' + encodeURIComponent(name) + '/rollback', {
            method: 'POST',
            body: JSON.stringify(payload),
        });
    }

    async uninstallEnvironment(name, payload) {
        return this.request('/api/environments/' + encodeURIComponent(name) + '/uninstall', {
            method: 'POST',
            body: JSON.stringify(payload),
        });
    }

    async quarantineGeneration(name, generation, reason) {
        return this.request(
            '/api/environments/' + encodeURIComponent(name)
            + '/generations/' + encodeURIComponent(generation) + '/quarantine',
            { method: 'POST', body: JSON.stringify({ reason }) }
        );
    }

    async clearGenerationQuarantine(name, generation) {
        return this.request(
            '/api/environments/' + encodeURIComponent(name)
            + '/generations/' + encodeURIComponent(generation) + '/clear-quarantine',
            { method: 'POST', body: JSON.stringify({}) }
        );
    }

    async collectGarbage(dryRun = true) {
        return this.request('/api/environments/gc', {
            method: 'POST',
            body: JSON.stringify({ dry_run: !!dryRun }),
        });
    }

    async getInfo() {
        return this.request('/api/info');
    }

    async getSchema(format = 'openai-chat') {
        return this.request('/api/schema?format=' + encodeURIComponent(format));
    }
}

const api = new AdminAPI(API_BASE, AUTH_TOKEN);
