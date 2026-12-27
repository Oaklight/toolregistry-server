// ============== Environments (packages, sources, tools, lifecycle) ==============
Object.assign(I18N.en, {
    'env.title': 'Managed Environments',
    'env.desc': 'Independent package, environment, source and tool diagnostics with lifecycle actions. Durable state only; execution wiring is reported honestly.',
    'env.provisionTitle': 'Stage / Upgrade (Provision)',
    'env.provisionDesc': 'Stage provisions an isolated venv and target probe without activation; upgrade stages and commits transactionally. Provisioning runs local commands and requires admin authentication.',
    'env.fieldEnvId': 'Environment id',
    'env.fieldGenId': 'Generation id (optional)',
    'env.fieldRequirements': 'Requirements (comma or newline)',
    'env.fieldConstraints': 'Constraints files (comma or newline)',
    'env.fieldFindLinks': 'Find links / wheelhouse',
    'env.fieldProbeImports': 'Probe imports',
    'env.fieldIndexUrl': 'Index URL',
    'env.fieldExtraIndex': 'Extra index URLs',
    'env.fieldResolver': 'Resolver',
    'env.fieldResolverPath': 'Resolver path (optional)',
    'env.fieldBasePython': 'Base python (optional)',
    'env.fieldTimeouts': 'Timeouts install/probe/venv (s)',
    'env.fieldOffline': 'Offline',
    'env.fieldNoDeps': 'No deps',
    'env.fieldExpectedGen': 'Expected generation (blank = null)',
    'env.fieldExpectedRev': 'Expected revision (optional)',
    'env.fieldBindings': 'Bindings JSON (array; env/gen/interpreter filled from the staged generation when omitted)',
    'env.stage': 'Stage generation',
    'env.upgrade': 'Upgrade environment',
    'env.provisionHint': 'Upgrade needs the environment id and expected generation (blank means null). Bindings are validated after staging; a failure leaves the active revision unchanged.',
    'env.actionTitle': 'Last Action / Diagnostic Detail',
    'env.recoveryTitle': 'Recovery, Quarantine & Garbage Collection',
    'env.recoveryDesc': 'Recovery evidence is reported after restart; GC collects only retired lease-free unpinned generations. Dry-run deletes nothing.',
    'env.gcDryRun': 'GC dry run',
    'env.gcCollect': 'GC collect',
    'env.environmentsTitle': 'Environments, Generations, Leases & Drain',
    'env.packagesTitle': 'Packages & Probe Diagnostics',
    'env.sourcesTitle': 'Sources (active bindings)',
    'env.toolsTitle': 'Tools (active bindings)',
    'env.revisionsTitle': 'Committed Revisions',
    'env.drainWait': 'Drain observation wait in seconds (0 to 300)',
    'env.unbound': 'Environment lifecycle is not attached to this admin server.',
    'env.unboundHint': 'Start AdminServer with environment_lifecycle=EnvironmentLifecycle(root, adapter=...).',
    'env.adapterBound': 'Binding adapter bound',
    'env.adapterUnbound': 'No binding adapter installed',
    'env.executionUnbound': 'Execution unbound',
    'env.executionNote': 'Committed bindings are durable configuration only. This admin panel does not register or route live target tool calls.',
    'env.activeRevision': 'Active revision',
    'env.noEnvironments': 'No managed environments yet.',
    'env.noPackages': 'No generation inventory yet.',
    'env.noSources': 'No active source bindings.',
    'env.noTools': 'No active tool bindings.',
    'env.noRevisions': 'No committed revisions yet.',
    'env.activeGeneration': 'Active generation',
    'env.rollbackPins': 'Rollback pins',
    'env.activeLeases': 'Active leases',
    'env.bindings': 'Bindings',
    'env.generations': 'Generations',
    'env.noBindings': 'No bindings',
    'env.rollback': 'Rollback',
    'env.rollbackTo': 'Roll back to {generation}',
    'env.uninstall': 'Uninstall',
    'env.drain': 'Observe drain',
    'env.inspect': 'Inspect',
    'env.quarantine': 'Quarantine',
    'env.clearQuarantine': 'Clear quarantine',
    'env.quarantined': 'Quarantined',
    'env.uninstalled': 'Uninstalled',
    'env.staged': 'Staged',
    'env.installed': 'Installed',
    'env.active': 'Active',
    'env.draining': 'Draining',
    'env.retired': 'Retired',
    'env.ready': 'Ready',
    'env.status': 'Status',
    'env.manifest': 'Manifest',
    'env.inventory': 'Inventory',
    'env.probe': 'Probe',
    'env.requirements': 'Requirements',
    'env.probeImports': 'Probe imports',
    'env.installs': 'Installs',
    'env.sourceId': 'Source id',
    'env.module': 'Module',
    'env.qualname': 'Qualname',
    'env.packageId': 'Package id',
    'env.toolId': 'Tool id',
    'env.schema': 'Schema',
    'env.callableWiring': 'Callable wiring',
    'env.notWired': 'Not wired (execution unbound)',
    'env.revisionId': 'Revision',
    'env.kind': 'Kind',
    'env.createdAt': 'Created',
    'env.environment': 'Environment',
    'env.generation': 'Generation',
    'env.previousGen': 'Previous generation',
    'env.republishedFrom': 'Republished from',
    'env.environments': 'Environments',
    'env.restarted': 'Restarted',
    'env.rebuiltRevision': 'Rebuilt revision',
    'env.orphanedLeases': 'Orphaned leases',
    'env.quarantinedList': 'Quarantined',
    'env.retiredDrains': 'Retired drains',
    'env.replayed': 'Replayed',
    'env.stageOk': 'Generation staged',
    'env.upgradeOk': 'Environment upgraded',
    'env.rollbackOk': 'Environment rolled back',
    'env.uninstallOk': 'Environment uninstalled',
    'env.quarantineOk': 'Generation quarantined',
    'env.clearQuarantineOk': 'Quarantine cleared',
    'env.drainObserved': 'Drain observation recorded',
    'env.gcDryOk': 'Garbage collection dry run complete',
    'env.gcCollectOk': 'Garbage collection complete',
    'env.generationDetail': 'Generation detail',
    'env.gcResult': 'Garbage collection result',
    'env.invalidNumber': 'Invalid number for {field}',
    'env.invalidBindingsJson': 'Bindings must be valid JSON',
    'env.bindingsArray': 'Bindings must be a JSON array',
    'env.envIdRequired': 'Environment id is required for this action',
    'env.invalidExpectedRev': 'Expected revision must be a positive integer',
    'env.confirmRollbackTitle': 'Roll back environment',
    'env.confirmRollback': 'Roll back "{environment}" to a retained rollback pin? Active calls drain without interruption.',
    'env.confirmUninstallTitle': 'Uninstall environment',
    'env.confirmUninstall': 'Uninstall "{environment}"? New admission stops immediately and active calls drain.',
    'env.confirmClearTitle': 'Clear quarantine',
    'env.confirmClear': 'Revalidate and clear quarantine for {generation}?',
    'env.confirmGcTitle': 'Collect garbage',
    'env.confirmGc': 'Collect retired, lease-free, unpinned generations now? This deletes their generation directories.',
    'env.quarantinePromptTitle': 'Quarantine generation',
    'env.quarantinePromptHint': 'Reason for quarantine (stored with the generation)',
    'env.noActiveGeneration': 'Environment has no active generation.',
    'env.noRollbackPins': 'Environment has no retained rollback pins.',
    'env.noRequirements': 'No requirements recorded',
    'env.manifestMissing': 'Manifest unavailable',
    'env.diagnostics': 'Diagnostics',
    'env.capabilities': 'Capabilities',
    'env.rollbackEnvironment': 'Environment rollback',
    'env.rollbackPinAction': 'Rollback to pin',
    'env.drainResult': 'Drain observation',
    'env.quarantineAction': 'Quarantine generation',
    'env.clearQuarantineAction': 'Clear quarantine',
    'env.gcDryRunAction': 'GC dry run',
    'env.gcCollectAction': 'GC collect',
    'env.committedNotice': 'Durable state already committed (revision {revision}, adapter sync {reason}): refresh state before retrying.',
});
Object.assign(I18N.zh, {
    'env.title': '托管环境',
    'env.desc': '独立管理包、环境、来源与工具，并提供诊断与生命周期操作。此处仅管理持久状态；执行接线会如实报告。',
    'env.provisionTitle': '暂存 / 升级（预置）',
    'env.provisionDesc': '暂存会创建隔离 venv 并执行目标探测但不激活；升级会原子地暂存并提交。预置会运行本地命令，需要管理员认证。',
    'env.fieldEnvId': '环境 id',
    'env.fieldGenId': '代次 id（可选）',
    'env.fieldRequirements': '依赖（逗号或换行分隔）',
    'env.fieldConstraints': '约束文件（逗号或换行分隔）',
    'env.fieldFindLinks': '查找目录 / wheelhouse',
    'env.fieldProbeImports': '探测导入模块',
    'env.fieldIndexUrl': '索引 URL',
    'env.fieldExtraIndex': '额外索引 URL',
    'env.fieldResolver': '解析器',
    'env.fieldResolverPath': '解析器路径（可选）',
    'env.fieldBasePython': '基础 python（可选）',
    'env.fieldTimeouts': '超时 安装/探测/venv（秒）',
    'env.fieldOffline': '离线',
    'env.fieldNoDeps': '不安装依赖',
    'env.fieldExpectedGen': '期望代次（留空为 null）',
    'env.fieldExpectedRev': '期望修订（可选）',
    'env.fieldBindings': '绑定 JSON（数组；省略时由暂存代次填充环境/代次/解释器）',
    'env.stage': '暂存代次',
    'env.upgrade': '升级环境',
    'env.provisionHint': '升级需要环境 id 与期望代次（留空为 null）。绑定在暂存后校验；失败不会改变当前修订。',
    'env.actionTitle': '最近操作 / 诊断详情',
    'env.recoveryTitle': '恢复、隔离与垃圾回收',
    'env.recoveryDesc': '重启后报告恢复证据；GC 仅回收已退役、无租约且未被固定的代次。预演不会删除任何内容。',
    'env.gcDryRun': 'GC 预演',
    'env.gcCollect': 'GC 回收',
    'env.environmentsTitle': '环境、代次、租约与排空',
    'env.packagesTitle': '包与探测诊断',
    'env.sourcesTitle': '来源（活动绑定）',
    'env.toolsTitle': '工具（活动绑定）',
    'env.revisionsTitle': '已提交修订',
    'env.drainWait': '排空观察等待秒数（0 到 300）',
    'env.unbound': '此管理服务器未挂载环境生命周期。',
    'env.unboundHint': '以 environment_lifecycle=EnvironmentLifecycle(root, adapter=...) 启动 AdminServer。',
    'env.adapterBound': '已绑定适配器',
    'env.adapterUnbound': '未安装绑定适配器',
    'env.executionUnbound': '执行未接线',
    'env.executionNote': '已提交绑定仅为持久配置。此管理面板不会注册或路由真实目标工具调用。',
    'env.activeRevision': '当前修订',
    'env.noEnvironments': '尚无托管环境。',
    'env.noPackages': '尚无代次清单。',
    'env.noSources': '尚无活动来源绑定。',
    'env.noTools': '尚无活动工具绑定。',
    'env.noRevisions': '尚无已提交修订。',
    'env.activeGeneration': '活动代次',
    'env.rollbackPins': '回滚固定点',
    'env.activeLeases': '活动租约',
    'env.bindings': '绑定',
    'env.generations': '代次',
    'env.noBindings': '无绑定',
    'env.rollback': '回滚',
    'env.rollbackTo': '回滚到 {generation}',
    'env.uninstall': '卸载',
    'env.drain': '观察排空',
    'env.inspect': '查看',
    'env.quarantine': '隔离',
    'env.clearQuarantine': '清除隔离',
    'env.quarantined': '已隔离',
    'env.uninstalled': '已卸载',
    'env.staged': '已暂存',
    'env.installed': '已安装',
    'env.active': '活动',
    'env.draining': '排空中',
    'env.retired': '已退役',
    'env.ready': '就绪',
    'env.status': '状态',
    'env.manifest': '清单',
    'env.inventory': '清单库存',
    'env.probe': '探测',
    'env.requirements': '依赖',
    'env.probeImports': '探测导入',
    'env.installs': '安装',
    'env.sourceId': '来源 id',
    'env.module': '模块',
    'env.qualname': '限定名',
    'env.packageId': '包 id',
    'env.toolId': '工具 id',
    'env.schema': '结构',
    'env.callableWiring': '可调用接线',
    'env.notWired': '未接线（执行未绑定）',
    'env.revisionId': '修订',
    'env.kind': '类型',
    'env.createdAt': '创建时间',
    'env.environment': '环境',
    'env.generation': '代次',
    'env.previousGen': '上一个代次',
    'env.republishedFrom': '重发布自',
    'env.environments': '环境',
    'env.restarted': '已重启',
    'env.rebuiltRevision': '重建修订',
    'env.orphanedLeases': '孤立租约',
    'env.quarantinedList': '隔离项',
    'env.retiredDrains': '已退役排空',
    'env.replayed': '重放',
    'env.stageOk': '代次已暂存',
    'env.upgradeOk': '环境已升级',
    'env.rollbackOk': '环境已回滚',
    'env.uninstallOk': '环境已卸载',
    'env.quarantineOk': '代次已隔离',
    'env.clearQuarantineOk': '隔离已清除',
    'env.drainObserved': '排空观察已记录',
    'env.gcDryOk': '垃圾回收预演完成',
    'env.gcCollectOk': '垃圾回收完成',
    'env.generationDetail': '代次详情',
    'env.gcResult': '垃圾回收结果',
    'env.invalidNumber': '{field} 的数字无效',
    'env.invalidBindingsJson': '绑定必须是有效的 JSON',
    'env.bindingsArray': '绑定必须是 JSON 数组',
    'env.envIdRequired': '此操作需要环境 id',
    'env.invalidExpectedRev': '期望修订必须是正整数',
    'env.confirmRollbackTitle': '回滚环境',
    'env.confirmRollback': '将“{environment}”回滚到保留的回滚固定点？活动调用会自然排空而不被打断。',
    'env.confirmUninstallTitle': '卸载环境',
    'env.confirmUninstall': '卸载“{environment}”？新准入会立即停止，活动调用继续排空。',
    'env.confirmClearTitle': '清除隔离',
    'env.confirmClear': '重新校验并清除 {generation} 的隔离？',
    'env.confirmGcTitle': '回收垃圾',
    'env.confirmGc': '现在回收已退役、无租约且未固定的代次？这会删除其代次目录。',
    'env.quarantinePromptTitle': '隔离代次',
    'env.quarantinePromptHint': '隔离原因（与代次一同存储）',
    'env.noActiveGeneration': '环境没有活动代次。',
    'env.noRollbackPins': '环境没有保留回滚固定点。',
    'env.noRequirements': '未记录依赖',
    'env.manifestMissing': '清单不可用',
    'env.diagnostics': '诊断',
    'env.capabilities': '能力',
    'env.rollbackEnvironment': '环境回滚',
    'env.rollbackPinAction': '回滚到固定点',
    'env.drainResult': '排空观察',
    'env.quarantineAction': '隔离代次',
    'env.clearQuarantineAction': '清除隔离',
    'env.gcDryRunAction': 'GC 预演',
    'env.gcCollectAction': 'GC 回收',
    'env.committedNotice': '持久状态已提交（修订 {revision}，适配器同步 {reason}）：重试前请刷新状态。',
});

let _envData = null;

function envValue(id) {
    const el = document.getElementById(id);
    return el ? String(el.value || '').trim() : '';
}

function envLines(id) {
    return envValue(id).split(/[\n,]+/).map((item) => item.trim()).filter(Boolean);
}

function envStatusBadge(status) {
    const value = status || 'unknown';
    const key = {
        active: 'env.active', staged: 'env.staged', draining: 'env.draining',
        retired: 'env.retired', quarantined: 'env.quarantined',
        installed: 'env.installed', uninstalled: 'env.uninstalled',
    }[value];
    const label = key ? t(key) : value;
    const cls = value === 'active' || value === 'installed' ? 'badge-success'
        : value === 'quarantined' ? 'badge-error'
        : value === 'draining' ? 'badge-warning'
        : 'badge-neutral';
    return `<span class="badge ${cls}">${escapeHtml(label)}</span>`;
}

function envDiagnosticsHtml(diags) {
    if (!Array.isArray(diags) || diags.length === 0) return '';
    return `<ul class="env-diagnostics" style="margin:8px 0 0;padding-left:18px;">` +
        diags.map((item) => {
            const severity = item.severity || 'error';
            const cls = severity === 'error' ? 'text-error'
                : severity === 'warning' ? 'badge-warning' : 'text-muted';
            const scope = item.environment_id
                ? ` <span class="mono text-muted">${escapeHtml(item.environment_id)}/${escapeHtml(item.generation_id || '')}</span>`
                : '';
            const hint = item.hint ? `<div class="form-hint">${escapeHtml(item.hint)}</div>` : '';
            return `<li style="font-size:var(--text-small);">
                <span class="${cls}">[${escapeHtml(severity)}]</span>
                <span class="mono">${escapeHtml(item.code || 'diagnostic')}</span>${scope}:
                ${escapeHtml(item.message || '')}${hint}</li>`;
        }).join('') + `</ul>`;
}

function envErrorHtml(error) {
    const data = (error && error.data) || {};
    const code = data.error || (error && error.code) || 'request_failed';
    const message = (error && error.message) || t('error.requestFailed');
    const parts = [
        `<div class="text-error" style="font-size:var(--text-body);"><strong>${escapeHtml(code)}</strong>: ${escapeHtml(message)}</div>`,
    ];
    const hint = data.hint || (error && error.hint);
    if (hint) parts.push(`<div class="form-hint" style="margin-top:8px;">${escapeHtml(hint)}</div>`);
    if (data.committed === true || (error && error.committed)) {
        parts.push(`<div class="notice" style="margin-top:8px;">` +
            `${escapeHtml(t('env.committedNotice', {
                revision: data.revision_id ?? error.revision_id ?? '',
                reason: data.reason || '',
            }))}</div>`);
    }
    if (data.details) {
        parts.push(`<pre class="mono" style="margin-top:8px;white-space:pre-wrap;overflow:auto;font-size:var(--text-small);">${escapeHtml(JSON.stringify(data.details, null, 2))}</pre>`);
    }
    return parts.join('');
}

function showEnvResult(title, data) {
    const card = document.getElementById('env-action-card');
    const body = document.getElementById('env-action-result');
    if (!card || !body) return;
    card.style.display = '';
    body.innerHTML = `<div class="card-title" style="font-size:var(--text-body);margin-bottom:8px;">${escapeHtml(title)}</div>
        <pre class="mono" style="white-space:pre-wrap;overflow:auto;max-height:50vh;font-size:var(--text-small);">${escapeHtml(JSON.stringify(data, null, 2))}</pre>`;
}

function showEnvErrorResult(error) {
    const card = document.getElementById('env-action-card');
    const body = document.getElementById('env-action-result');
    if (!card || !body) return;
    card.style.display = '';
    body.innerHTML = envErrorHtml(error);
    showToast((error && error.message) || t('error.requestFailed'), 'error');
}

function showEnvLocalError(message) {
    showEnvErrorResult(new Error(message));
}

function clearEnvAction() {
    const card = document.getElementById('env-action-card');
    const body = document.getElementById('env-action-result');
    if (body) body.innerHTML = '';
    if (card) card.style.display = 'none';
}

function envSetBusy(busy) {
    ['env-stage-btn', 'env-upgrade-btn'].forEach((id) => {
        const el = document.getElementById(id);
        if (el) el.disabled = !!busy;
    });
}

function envParseNumber(id, key, payload) {
    const raw = envValue(id);
    if (!raw) return;
    const value = Number(raw);
    if (!Number.isFinite(value)) throw new Error(t('env.invalidNumber', { field: key }));
    payload[key] = value;
}

function envProvisioningPayload() {
    const payload = {};
    const envId = envValue('env-provision-env');
    if (envId) payload.environment_id = envId;
    const genId = envValue('env-provision-gen');
    if (genId) payload.generation_id = genId;
    const arrays = [
        ['env-requirements', 'requirements'],
        ['env-constraints', 'constraints'],
        ['env-find-links', 'find_links'],
        ['env-probe-imports', 'probe_imports'],
        ['env-extra-index', 'extra_index_urls'],
    ];
    arrays.forEach(([id, key]) => {
        const values = envLines(id);
        if (values.length) payload[key] = values;
    });
    const scalars = [
        ['env-index-url', 'index_url'],
        ['env-resolver-path', 'resolver_path'],
        ['env-base-python', 'base_python'],
    ];
    scalars.forEach(([id, key]) => {
        const value = envValue(id);
        if (value) payload[key] = value;
    });
    const resolver = envValue('env-resolver');
    if (resolver) payload.resolver = resolver;
    ['env-install-timeout', 'env-probe-timeout', 'env-venv-timeout'].forEach((id, index) => {
        envParseNumber(id, ['install_timeout', 'probe_timeout', 'venv_timeout'][index], payload);
    });
    if (document.getElementById('env-offline')?.checked) payload.offline = true;
    if (document.getElementById('env-no-deps')?.checked) payload.no_deps = true;
    return payload;
}

function envReadBindings() {
    const raw = envValue('env-bindings');
    if (!raw) return [];
    let parsed;
    try {
        parsed = JSON.parse(raw);
    } catch (e) {
        throw new Error(t('env.invalidBindingsJson') + ': ' + e.message);
    }
    if (!Array.isArray(parsed)) throw new Error(t('env.bindingsArray'));
    return parsed;
}

function envExpectedGeneration() {
    const raw = envValue('env-expected-generation');
    return raw || null;
}

function envExpectedRevision(payload) {
    const raw = envValue('env-expected-revision');
    if (!raw) return;
    if (!/^\d+$/.test(raw) || Number(raw) < 1) {
        throw new Error(t('env.invalidExpectedRev'));
    }
    payload.expected_revision = Number(raw);
}

async function submitEnvStage() {
    envSetBusy(true);
    try {
        const payload = envProvisioningPayload();
        const result = await api.stageEnvironment(payload);
        showToast(t('env.stageOk'), 'success');
        showEnvResult(t('env.stageOk'), result);
        await refreshEnvironments();
    } catch (e) {
        showEnvErrorResult(e);
    } finally {
        envSetBusy(false);
    }
}

async function submitEnvUpgrade() {
    const envId = envValue('env-provision-env');
    if (!envId) {
        showEnvLocalError(t('env.envIdRequired'));
        return;
    }
    envSetBusy(true);
    try {
        const payload = envProvisioningPayload();
        payload.environment_id = envId;
        payload.bindings = envReadBindings();
        payload.expected_generation = envExpectedGeneration();
        envExpectedRevision(payload);
        const result = await api.upgradeEnvironment(envId, payload);
        showToast(t('env.upgradeOk'), 'success');
        showEnvResult(t('env.upgradeOk'), result);
        await refreshEnvironments();
    } catch (e) {
        showEnvErrorResult(e);
    } finally {
        envSetBusy(false);
    }
}

async function envRunAction(labelKey, runner, refresh = true) {
    try {
        const result = await runner();
        showToast(t(labelKey), 'success');
        showEnvResult(t(labelKey), result);
        if (refresh) await refreshEnvironments();
    } catch (e) {
        showEnvErrorResult(e);
        if (refresh && (e.data && e.data.committed === true)) {
            await refreshEnvironments();
        }
    }
}

function envFind(environmentId) {
    return (_envData && Array.isArray(_envData.environments))
        ? _envData.environments.find((item) => item.environment_id === environmentId)
        : null;
}

function envCas(env, extra = {}) {
    const payload = { expected_generation: env.active_generation ?? null };
    if (typeof env.active_revision === 'number') payload.expected_revision = env.active_revision;
    return Object.assign(payload, extra);
}

function rollbackEnvironment(environmentId) {
    const env = envFind(environmentId);
    if (!env) return;
    if (!env.active_generation) {
        showEnvLocalError(t('env.noActiveGeneration'));
        return;
    }
    if (!(env.rollback_pins || []).length) {
        showEnvLocalError(t('env.noRollbackPins'));
        return;
    }
    showConfirm(t('env.confirmRollbackTitle'),
        t('env.confirmRollback', { environment: environmentId }),
        () => envRunAction('env.rollbackOk', () => api.rollbackEnvironment(
            environmentId, envCas(env, { target_generation: null }))));
}

function rollbackToGeneration(environmentId, targetGeneration) {
    const env = envFind(environmentId);
    if (!env) return;
    showConfirm(t('env.confirmRollbackTitle'),
        t('env.confirmRollback', { environment: environmentId }),
        () => envRunAction('env.rollbackOk', () => api.rollbackEnvironment(
            environmentId, envCas(env, { target_generation: targetGeneration }))));
}

function uninstallEnvironment(environmentId) {
    const env = envFind(environmentId);
    if (!env) return;
    showConfirm(t('env.confirmUninstallTitle'),
        t('env.confirmUninstall', { environment: environmentId }),
        () => envRunAction('env.uninstallOk', () => api.uninstallEnvironment(
            environmentId, envCas(env))), 'danger');
}

function observeDrain(environmentId, generationId) {
    const rawWait = envValue('env-drain-wait');
    let wait;
    if (rawWait) {
        wait = Number(rawWait);
        if (!Number.isFinite(wait) || wait < 0 || wait > 300) {
            showEnvLocalError(t('env.invalidNumber', { field: 'wait' }));
            return;
        }
    }
    envRunAction('env.drainObserved',
        () => api.getEnvironmentDrain(environmentId, generationId, wait));
}

function quarantineGeneration(environmentId, generationId) {
    showPrompt(t('env.quarantinePromptTitle'), t('env.quarantinePromptHint'), (reason) => {
        envRunAction('env.quarantineOk',
            () => api.quarantineGeneration(environmentId, generationId, reason));
    });
}

function clearQuarantine(environmentId, generationId) {
    showConfirm(t('env.confirmClearTitle'),
        t('env.confirmClear', { generation: generationId }),
        () => envRunAction('env.clearQuarantineOk',
            () => api.clearGenerationQuarantine(environmentId, generationId)));
}

async function inspectGeneration(environmentId, generationId) {
    try {
        const result = await api.getEnvironmentGeneration(environmentId, generationId);
        showEnvResult(t('env.generationDetail'), result);
    } catch (e) {
        showEnvErrorResult(e);
    }
}

async function inspectRevision(revisionId) {
    try {
        const result = await api.getEnvironmentRevision(revisionId);
        showEnvResult(t('env.revisionId') + ' ' + revisionId, result);
    } catch (e) {
        showEnvErrorResult(e);
    }
}

function renderGcResult(result) {
    const box = document.getElementById('env-gc-result');
    if (!box) return;
    box.style.display = '';
    box.innerHTML = `<h3 class="card-title" style="font-size:var(--text-body);margin-bottom:8px;">${escapeHtml(t('env.gcResult'))}</h3>
        <pre class="mono" style="white-space:pre-wrap;overflow:auto;max-height:40vh;font-size:var(--text-small);">${escapeHtml(JSON.stringify(result, null, 2))}</pre>`;
}

async function runGcDryRun() {
    try {
        const result = await api.collectGarbage(true);
        renderGcResult(result);
        showToast(t('env.gcDryOk'), 'success');
    } catch (e) {
        showEnvErrorResult(e);
    }
}

function runGcCollect() {
    showConfirm(t('env.confirmGcTitle'), t('env.confirmGc'), async () => {
        try {
            const result = await api.collectGarbage(false);
            renderGcResult(result);
            showToast(t('env.gcCollectOk'), 'success');
            await refreshEnvironments();
        } catch (e) {
            showEnvErrorResult(e);
        }
    }, 'danger');
}

function envEmptyHtml(message, hint) {
    return `<div class="empty-state"><div class="empty-state-text">${escapeHtml(message)}</div>` +
        (hint ? `<div class="form-hint">${escapeHtml(hint)}</div>` : '') + `</div>`;
}

function envUnboundSections(data) {
    const html = envEmptyHtml(data.message || t('env.unbound'), data.hint || t('env.unboundHint'));
    ['env-recovery-body', 'env-environments-body', 'env-packages-body',
        'env-sources-body', 'env-tools-body', 'env-revisions-body']
        .forEach((id) => {
            const el = document.getElementById(id);
            if (el) el.innerHTML = html;
        });
    envSetBusy(true);
}

function renderEnvStatus(data) {
    const body = document.getElementById('env-status-body');
    if (!body) return;
    if (!data.available) {
        body.innerHTML = envEmptyHtml(data.message || t('env.unbound'), data.hint || t('env.unboundHint'));
        envSetBusy(true);
        return;
    }
    envSetBusy(false);
    const life = data.lifecycle || {};
    const adapter = life.adapter || {};
    const execution = life.execution || {};
    const adapterLabel = adapter.bound ? t('env.adapterBound') : t('env.adapterUnbound');
    const adapterBadge = adapter.bound ? 'badge-success' : 'badge-warning';
    body.innerHTML = `
        <div class="flex gap-2" style="flex-wrap:wrap;align-items:center;margin-bottom:8px;">
            <span class="badge ${adapterBadge}">${escapeHtml(adapterLabel)}${adapter.class ? ': ' + escapeHtml(adapter.class) : ''}</span>
            <span class="badge badge-warning">${escapeHtml(t('env.executionUnbound'))}</span>
            <span class="text-muted">${escapeHtml(t('env.activeRevision'))}: ${escapeHtml(String(data.active_revision ?? '—'))}</span>
            <span class="text-muted mono">${escapeHtml(life.root || '')}</span>
        </div>
        <div class="notice" style="margin-bottom:8px;">${escapeHtml(t('env.executionNote'))}</div>
        ${envDiagnosticsHtml(data.diagnostics)}
        <div class="form-hint" style="margin-top:8px;">${escapeHtml(t('env.capabilities'))}: ${escapeHtml((data.capabilities || []).join(', '))}</div>`;
}

function envRecoveryHtml(data) {
    const report = data.recovery_report || {};
    const list = (items) => (Array.isArray(items) && items.length)
        ? items.map((item) => `${escapeHtml(item.environment_id)}/${escapeHtml(item.generation_id)}`).join(', ')
        : '—';
    return `
        <div class="stats-grid" style="margin-bottom:8px;">
            <div class="stat-card"><div class="stat-value">${escapeHtml(String(report.restarted ?? false))}</div><div class="stat-label">${escapeHtml(t('env.restarted'))}</div></div>
            <div class="stat-card"><div class="stat-value">${escapeHtml(String(report.rebuilt_revision ?? '—'))}</div><div class="stat-label">${escapeHtml(t('env.rebuiltRevision'))}</div></div>
            <div class="stat-card"><div class="stat-value">${escapeHtml(String(report.orphaned_leases ?? 0))}</div><div class="stat-label">${escapeHtml(t('env.orphanedLeases'))}</div></div>
            <div class="stat-card"><div class="stat-value">${escapeHtml(String((report.quarantined || []).length))}</div><div class="stat-label">${escapeHtml(t('env.quarantinedList'))}</div></div>
            <div class="stat-card"><div class="stat-value">${escapeHtml(String((report.retired_drains || []).length))}</div><div class="stat-label">${escapeHtml(t('env.retiredDrains'))}</div></div>
        </div>
        <div class="text-muted" style="font-size:var(--text-small);">${escapeHtml(t('env.quarantinedList'))}: ${list(report.quarantined)} · ${escapeHtml(t('env.replayed'))}: ${escapeHtml(String(report.replayed ?? false))}</div>
        ${envDiagnosticsHtml(data.recovery_diagnostics)}`;
}

function renderEnvRecovery(data) {
    const body = document.getElementById('env-recovery-body');
    if (!body) return;
    body.innerHTML = envRecoveryHtml(data);
}

function envGenerationMeta(gen) {
    const counts = [];
    const inv = gen.inventory || [];
    counts.push(`${t('env.inventory')}: ${inv.length}`);
    if (gen.probe) counts.push(`${t('env.probe')}: ${gen.probe.ok ? 'ok' : 'failed'}`);
    if (gen.manifest_error) counts.push(`${t('env.manifestMissing')}: ${gen.manifest_error.message || ''}`);
    if (gen.quarantine_reason) counts.push(`${t('env.quarantined')}: ${gen.quarantine_reason}`);
    return `<div class="text-muted" style="font-size:var(--text-small);">${escapeHtml(counts.join(' · '))}</div>
        ${envDiagnosticsHtml(gen.diagnostics)}`;
}

function envGenerationRow(env, gen) {
    const envId = env.environment_id;
    const genId = gen.generation_id;
    const quarantined = gen.status === 'quarantined';
    const isActive = env.active_generation === genId;
    return `<tr>
        <td class="mono">${escapeHtml(genId)}</td>
        <td>${envStatusBadge(gen.status)}</td>
        <td>${escapeHtml(String(gen.active_leases ?? 0))}</td>
        <td>${envGenerationMeta(gen)}</td>
        <td style="white-space:nowrap;">
            <button class="btn btn-secondary btn-sm env-action-btn" onclick="observeDrain('${escapeJsAttr(envId)}','${escapeJsAttr(genId)}')">${escapeHtml(t('env.drain'))}</button>
            <button class="btn btn-secondary btn-sm env-action-btn" onclick="inspectGeneration('${escapeJsAttr(envId)}','${escapeJsAttr(genId)}')">${escapeHtml(t('env.inspect'))}</button>
            ${quarantined
                ? `<button class="btn btn-primary btn-sm env-action-btn" onclick="clearQuarantine('${escapeJsAttr(envId)}','${escapeJsAttr(genId)}')">${escapeHtml(t('env.clearQuarantine'))}</button>`
                : `<button class="btn btn-secondary btn-sm env-action-btn" onclick="quarantineGeneration('${escapeJsAttr(envId)}','${escapeJsAttr(genId)}')">${escapeHtml(t('env.quarantine'))}</button>`}
            ${(!isActive && (env.rollback_pins || []).includes(genId))
                ? `<button class="btn btn-secondary btn-sm env-action-btn" onclick="rollbackToGeneration('${escapeJsAttr(envId)}','${escapeJsAttr(genId)}')">${escapeHtml(t('env.rollbackPinAction'))}</button>`
                : ''}
        </td>
    </tr>`;
}

function envEnvironmentCard(env) {
    const envId = env.environment_id;
    const pins = env.rollback_pins || [];
    const bindings = env.bindings || [];
    const rows = (env.generations || []).map((gen) => envGenerationRow(env, gen)).join('');
    const pinBtns = pins.map((pin) =>
        `<button class="btn btn-secondary btn-sm env-action-btn" onclick="rollbackToGeneration('${escapeJsAttr(envId)}','${escapeJsAttr(pin)}')">${escapeHtml(t('env.rollbackTo', { generation: pin }))}</button>`
    ).join('');
    return `<div class="card" style="margin-bottom:12px;">
        <div class="card-header">
            <div>
                <h3 class="card-title" style="font-size:var(--text-body);">
                    <span class="mono">${escapeHtml(envId)}</span> ${envStatusBadge(env.status)}
                </h3>
                <div class="text-muted" style="font-size:var(--text-small);">
                    ${escapeHtml(t('env.activeGeneration'))}: ${escapeHtml(env.active_generation || '—')} ·
                    ${escapeHtml(t('env.activeLeases'))}: ${escapeHtml(String(env.active_leases ?? 0))} ·
                    ${escapeHtml(t('env.rollbackPins'))}: ${escapeHtml(pins.join(', ') || '—')} ·
                    ${escapeHtml(t('env.bindings'))}: ${escapeHtml(String(bindings.length))}
                </div>
            </div>
            <div class="flex gap-2" style="flex-wrap:wrap;">
                ${pins.length && env.active_generation ? `<button class="btn btn-secondary btn-sm env-action-btn" onclick="rollbackEnvironment('${escapeJsAttr(envId)}')">${escapeHtml(t('env.rollback'))}</button>` : ''}
                ${pinBtns}
                ${env.status !== 'uninstalled' ? `<button class="btn btn-danger btn-sm env-action-btn" onclick="uninstallEnvironment('${escapeJsAttr(envId)}')">${escapeHtml(t('env.uninstall'))}</button>` : ''}
            </div>
        </div>
        <div class="card-body">
            ${bindings.length ? `<div class="text-muted" style="font-size:var(--text-small);margin-bottom:8px;">${escapeHtml(t('env.bindings'))}: ${escapeHtml(bindings.map((b) => b.tool_id).join(', '))}</div>` : ''}
            <div class="table-container">
                <table>
                    <thead><tr>
                        <th>${escapeHtml(t('env.generation'))}</th>
                        <th>${escapeHtml(t('env.status'))}</th>
                        <th>${escapeHtml(t('env.activeLeases'))}</th>
                        <th>${escapeHtml(t('env.diagnostics'))}</th>
                        <th></th>
                    </tr></thead>
                    <tbody>${rows || `<tr><td colspan="5" class="text-muted">${escapeHtml(t('env.noEnvironments'))}</td></tr>`}</tbody>
                </table>
            </div>
        </div>
    </div>`;
}

function renderEnvEnvironments(data) {
    const body = document.getElementById('env-environments-body');
    if (!body) return;
    if (!data.environments || !data.environments.length) {
        body.innerHTML = envEmptyHtml(t('env.noEnvironments'), '');
        return;
    }
    body.innerHTML = data.environments.map(envEnvironmentCard).join('');
}

function renderEnvPackages(data) {
    const body = document.getElementById('env-packages-body');
    if (!body) return;
    const packages = data.packages || [];
    const generations = data.package_generations || [];
    const packageCards = packages.length
        ? packages.map((pkg) => `<div class="source-card" style="margin-bottom:8px;">
            <div class="source-card-header"><strong class="mono">${escapeHtml(pkg.name)}</strong></div>
            <div class="text-muted" style="font-size:var(--text-small);">${escapeHtml(t('env.installs'))}: ${escapeHtml((pkg.installs || []).map((item) =>
                `${item.environment_id}/${item.generation_id}=${item.version} (${item.status})`).join(', '))}</div>
        </div>`).join('')
        : envEmptyHtml(t('env.noPackages'), '');
    const genCards = generations.map((gen) => {
        const imports = (gen.probe && gen.probe.imports) || [];
        const importList = imports.length
            ? imports.map((item) => `<li class="mono" style="font-size:var(--text-small);">${escapeHtml(item.module)}: ${item.ok ? 'ok' : 'FAILED ' + escapeHtml(item.error || '')}</li>`).join('')
            : `<li class="text-muted" style="font-size:var(--text-small);">—</li>`;
        const inventory = (gen.inventory || []).map((item) =>
            `<span class="badge badge-neutral mono">${escapeHtml(item.name)}==${escapeHtml(item.version)}</span>`).join(' ');
        const reqs = (gen.requirements || []).length ? gen.requirements.join(', ') : t('env.noRequirements');
        return `<div class="card" style="margin-bottom:8px;">
            <div class="card-body">
                <div><strong class="mono">${escapeHtml(gen.environment_id)}/${escapeHtml(gen.generation_id)}</strong> ${envStatusBadge(gen.status)}</div>
                <div class="text-muted" style="font-size:var(--text-small);">${escapeHtml(t('env.requirements'))}: ${escapeHtml(reqs)} · ${escapeHtml(t('env.fieldResolver'))}: ${escapeHtml(gen.resolver || '—')} · Python ${escapeHtml(gen.python_version || '—')}</div>
                <div style="margin-top:6px;">${inventory || `<span class="text-muted">${escapeHtml(t('env.inventory'))}: 0</span>`}</div>
                <div style="margin-top:6px;">${escapeHtml(t('env.probeImports'))}: <ul style="margin:4px 0 0;padding-left:18px;">${importList}</ul></div>
                ${gen.manifest_error ? `<div class="text-error" style="font-size:var(--text-small);margin-top:6px;">${escapeHtml(t('env.manifestMissing'))}: ${escapeHtml(gen.manifest_error.message || '')}</div>` : ''}
                ${envDiagnosticsHtml(gen.diagnostics)}
            </div>
        </div>`;
    }).join('');
    body.innerHTML = `<h3 class="card-title" style="font-size:var(--text-body);margin-bottom:8px;">${escapeHtml(t('env.packagesTitle'))}</h3>
        ${packageCards}
        <h3 class="card-title" style="font-size:var(--text-body);margin:12px 0 8px;">${escapeHtml(t('env.generations'))}</h3>
        ${genCards || envEmptyHtml(t('env.noPackages'), '')}`;
}

function renderEnvSources(data) {
    const body = document.getElementById('env-sources-body');
    if (!body) return;
    const sources = data.sources || [];
    if (!sources.length) {
        body.innerHTML = envEmptyHtml(t('env.noSources'), '');
        return;
    }
    body.innerHTML = sources.map((src) => `<div class="card" style="margin-bottom:8px;">
        <div class="card-body">
            <div><strong class="mono">${escapeHtml(src.source_id)}</strong> ${src.execution_wired ? '' : `<span class="badge badge-warning">${escapeHtml(t('env.notWired'))}</span>`}</div>
            <div class="text-muted" style="font-size:var(--text-small);">
                ${escapeHtml(t('env.module'))}: <span class="mono">${escapeHtml(src.module || '')}</span>
                ${src.qualname ? ` · ${escapeHtml(t('env.qualname'))}: <span class="mono">${escapeHtml(src.qualname)}</span>` : ''}
                · ${escapeHtml(t('env.environment'))}: ${escapeHtml(src.environment_id || '')}/${escapeHtml(src.generation_id || '')}
                ${src.package_id ? ` · ${escapeHtml(t('env.packageId'))}: ${escapeHtml(src.package_id)}` : ''}
            </div>
            <div style="margin-top:6px;">${escapeHtml(t('env.toolsTitle'))}: ${escapeHtml((src.tool_ids || []).join(', ') || '—')}</div>
            <div class="text-muted mono" style="font-size:var(--text-small);margin-top:4px;">${escapeHtml(src.interpreter_path || '')}</div>
            ${envDiagnosticsHtml(src.diagnostics)}
        </div>
    </div>`).join('');
}

function renderEnvTools(data) {
    const body = document.getElementById('env-tools-body');
    if (!body) return;
    const tools = data.tools || [];
    if (!tools.length) {
        body.innerHTML = envEmptyHtml(t('env.noTools'), '');
        return;
    }
    body.innerHTML = `<div class="table-container"><table>
        <thead><tr>
            <th>${escapeHtml(t('env.toolId'))}</th>
            <th>${escapeHtml(t('env.environment'))}</th>
            <th>${escapeHtml(t('env.sourceId'))}</th>
            <th>${escapeHtml(t('env.module'))}</th>
            <th>${escapeHtml(t('env.schema'))}</th>
            <th>${escapeHtml(t('env.callableWiring'))}</th>
            <th>${escapeHtml(t('env.diagnostics'))}</th>
        </tr></thead>
        <tbody>${tools.map((tool) => `<tr>
            <td class="mono">${escapeHtml(tool.tool_id)}</td>
            <td class="mono">${escapeHtml(tool.environment_id)}/${escapeHtml(tool.generation_id)} ${envStatusBadge(tool.generation_status)}</td>
            <td class="mono">${escapeHtml(tool.source_id)}</td>
            <td class="mono">${escapeHtml(tool.module)}${tool.qualname ? '.' + escapeHtml(tool.qualname) : ''}</td>
            <td>${tool.schema ? 'yes' : '—'}</td>
            <td><span class="badge ${tool.execution_wired ? 'badge-success' : 'badge-warning'}">${escapeHtml(tool.execution_wired ? t('env.active') : t('env.notWired'))}</span></td>
            <td>${envDiagnosticsHtml(tool.diagnostics)}</td>
        </tr>`).join('')}</tbody>
    </table></div>`;
}

function renderEnvRevisions(data) {
    const body = document.getElementById('env-revisions-body');
    if (!body) return;
    const revisions = data.revisions || [];
    if (!revisions.length) {
        body.innerHTML = envEmptyHtml(t('env.noRevisions'), '');
        return;
    }
    body.innerHTML = `<div class="table-container"><table>
        <thead><tr>
            <th>${escapeHtml(t('env.revisionId'))}</th>
            <th>${escapeHtml(t('env.kind'))}</th>
            <th>${escapeHtml(t('env.createdAt'))}</th>
            <th>${escapeHtml(t('env.environment'))}</th>
            <th>${escapeHtml(t('env.generation'))}</th>
            <th>${escapeHtml(t('env.previousGen'))}</th>
            <th>${escapeHtml(t('env.republishedFrom'))}</th>
            <th>${escapeHtml(t('env.bindings'))}</th>
            <th></th>
        </tr></thead>
        <tbody>${revisions.map((rev) => `<tr>
            <td class="mono">${escapeHtml(String(rev.revision_id))} ${rev.revision_id === data.active_revision ? `<span class="badge badge-success">${escapeHtml(t('env.active'))}</span>` : ''}</td>
            <td>${escapeHtml(rev.kind || '')}</td>
            <td class="mono" style="font-size:var(--text-small);">${escapeHtml(rev.created_at || '')}</td>
            <td class="mono">${escapeHtml(rev.environment_id || '—')}</td>
            <td class="mono">${escapeHtml(rev.generation_id || '—')}</td>
            <td class="mono">${escapeHtml(rev.previous_generation_id || '—')}</td>
            <td class="mono">${escapeHtml(rev.republished_from ?? '—')}</td>
            <td>${escapeHtml(String(rev.binding_count ?? 0))}</td>
            <td><button class="btn btn-secondary btn-sm env-action-btn" onclick="inspectRevision(${Number(rev.revision_id)})">${escapeHtml(t('env.inspect'))}</button></td>
        </tr>`).join('')}</tbody>
    </table></div>`;
}

async function refreshEnvironments() {
    const statusBody = document.getElementById('env-status-body');
    try {
        const data = await api.getEnvironments();
        _envData = data;
        renderEnvStatus(data);
        if (!data.available) {
            envUnboundSections(data);
            return;
        }
        renderEnvRecovery(data);
        renderEnvEnvironments(data);
        renderEnvPackages(data);
        renderEnvSources(data);
        renderEnvTools(data);
        renderEnvRevisions(data);
    } catch (e) {
        const html = envEmptyHtml(e.message || t('error.requestFailed'), '');
        if (statusBody) statusBody.innerHTML = html;
    }
}
