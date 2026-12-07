/* ============================================
   Muse Hub · AI 导演五维优化、创作圣经提炼与外部多模型 API 供应商管理 (prompt_studio_tools.js)
   ============================================ */

Object.assign(PromptStudio, {
  /* ========== 5 维质量诊断与一键自动优化 ========== */
  async runAutoOptimize() {
    const inp = $('psInput');
    const cvInp = $('cvPromptInput');
    const draft = ((inp?.value || '').trim() || (cvInp?.value || '').trim());
    if (!draft) return toast('请先在 AI 导演输入框或画布提示词框里写一点想法', 'warn');

    const btn = $('psOptBtn');
    if (btn) { btn.disabled = true; btn.textContent = '诊断中…'; }
    const ctx = (typeof Canvas !== 'undefined' && Canvas.getDirectorContext) ? Canvas.getDirectorContext() : {};
    const provider_id = $('psProvSel')?.value || '';
    const model = $('psModelSel')?.value || '';
    const curParams = this._getCurrentParams();

    try {
      const r = await api('/admin/prompt-studio/optimize', {
        method: 'POST',
        body: JSON.stringify({
          prompt: draft,
          kind: ctx.kind || 'video',
          aspect_ratio: ctx.aspect_ratio || '',
          duration: ctx.duration || null,
          has_ref: Boolean(ctx.has_ref),
          edit_mode: ctx.edit_mode || '',
          provider_id,
          model,
          reasoning_effort: curParams.reasoning_effort,
          temperature: curParams.temperature,
          max_tokens: curParams.max_tokens,
          params: curParams,
        }),
      });
      this.lastOptimizeResult = r;
      this._renderOptimizeCard(r);
      toast(`✓ 五维诊断完成（综合 ${r.overall_score || 85} 分）`, 'ok');
    } catch (e) {
      toast('自动优化失败：' + e.message, 'bad');
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = '⚡ 优化'; }
    }
  },

  _renderOptimizeCard(r) {
    const card = $('psOptCard');
    if (!card) return;
    card.hidden = false;
    const dimsHtml = (r.dimensions || []).map(d =>
      `<div class="ps-opt-dim"><b>${esc(d.score ?? '-') }分</b> · ${esc(d.name || '')}<div class="text-muted">${esc(d.comment || '')}</div></div>`
    ).join('');
    const issuesHtml = (r.issues || []).length
      ? `<div style="margin:5px 0;color:#b45309"><b>发现短板/冲突：</b>${r.issues.map(esc).join('；')}</div>`
      : '';
    card.innerHTML = `
      <div class="ps-opt-score-row">
        <div><b>⚡ 五维自动优化结果</b> <span class="text-muted" style="font-size:11px">(${esc(r.provider || '')} · ${esc(r.model || '')})</span></div>
        <div style="display:flex;align-items:center;gap:8px">
          <span class="ps-opt-score-badge">${esc(r.overall_score ?? 85)} / 100</span>
          <button type="button" class="ps-tiny-op" onclick="$('psOptCard').hidden=true">✕</button>
        </div>
      </div>
      ${dimsHtml ? `<div class="ps-opt-dims">${dimsHtml}</div>` : ''}
      ${issuesHtml}
      <div class="ps-pc-body" style="background:var(--bg-card,#fff);border:1px solid var(--border);border-radius:8px;margin:6px 0">${esc(r.optimized_prompt || '')}</div>
      <div style="display:flex;flex-wrap:wrap;gap:6px">
        <button type="button" class="ps-pc-btn primary" onclick="PromptStudio.applyOptimized(true)">⚡ 直接在画布生成</button>
        <button type="button" class="ps-pc-btn" onclick="PromptStudio.applyOptimized(false)">📥 填入画布</button>
        ${r.optimized_prompt_en ? `<button type="button" class="ps-pc-btn" onclick="PromptStudio.applyOptimized(false, true)">🌐 填入英文版</button>` : ''}
        <button type="button" class="ps-pc-btn" onclick="PromptStudio.refineOptimized()">💬 送进对话续改</button>
      </div>`;
  },

  refineOptimized() {
    const opt = (this.lastOptimizeResult && this.lastOptimizeResult.optimized_prompt) || '';
    if (!opt) return toast('暂无可续改的优化结果', 'warn');
    if ($('psOptCard')) $('psOptCard').hidden = true;
    this.sendQuick(`基于刚优化的版本继续帮我细化运镜与氛围：\n${opt}`);
  },

  applyOptimized(autoRun = false, useEn = false) {
    const r = this.lastOptimizeResult;
    if (!r) return;
    const text = useEn ? (r.optimized_prompt_en || r.optimized_prompt) : r.optimized_prompt;
    if (!text) return;
    const ctx = (typeof Canvas !== 'undefined' && Canvas.getDirectorContext) ? Canvas.getDirectorContext() : {};
    if (typeof Canvas !== 'undefined' && Canvas.applyDirectorPrompt) {
      Canvas.applyDirectorPrompt(text, { kind: ctx.kind, aspect_ratio: ctx.aspect_ratio, duration: ctx.duration }, autoRun);
    }
  },

  /* ========== 创作圣经 & 长期记忆压缩 ========== */
  async saveStyleBible() {
    if (!this.currentSession) return;
    const val = ($('psStyleBibleInput')?.value || '').trim();
    try {
      const d = await api(`/admin/prompt-studio/sessions/${encodeURIComponent(this.currentSession.id)}`, {
        method: 'PUT',
        body: JSON.stringify({ style_bible: val }),
      });
      this.currentSession = d.session;
      toast('✓ 创作圣经已永久锁定，后续每轮自动遵守', 'ok');
    } catch (e) {
      toast('保存失败：' + e.message, 'bad');
    }
  },

  async compactMemoryNow() {
    if (!this.currentSession) return;
    const btn = $('psCompactBtn');
    if (btn) { btn.disabled = true; btn.textContent = '提炼中…'; }
    try {
      const d = await api(`/admin/prompt-studio/sessions/${encodeURIComponent(this.currentSession.id)}/compact`, {
        method: 'POST',
        body: JSON.stringify({
          provider_id: $('psProvSel')?.value || '',
          model: $('psModelSel')?.value || '',
          keep_recent: 4,
        }),
      });
      this.currentSession = d.session;
      this.renderSession();
      toast('✓ 已将早期对话浓缩进长期记忆与创作圣经', 'ok');
    } catch (e) {
      toast('提炼记忆失败：' + e.message, 'bad');
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = '🧠 立即提炼记忆'; }
    }
  },

  /* =========================================================================
     外部大模型 API 管理（设置页卡片 + 导演抽屉快捷弹窗共用）
     ========================================================================= */
  async renderSettingsProviders(targetId = 'llmProvidersRoot') {
    const root = $(targetId);
    if (!root) return;
    await this.loadMeta(true);

    const enabledProvs = this.providers.filter(p => p.enabled !== false);
    const buildModelOpts = (pid, selectedModel) => {
      const p = enabledProvs.find(x => x.id === pid) || enabledProvs[0];
      const list = (p && p.models && p.models.length) ? [...p.models] : ['muse-spark'];
      if (selectedModel && !list.includes(selectedModel)) list.unshift(selectedModel);
      return list.map(m => `<option value="${esc(m)}" ${m === selectedModel ? 'selected' : ''}>${esc(m)}</option>`).join('');
    };
    const chatP = this.defaults.chat_provider_id || 'builtin_muse';
    const chatM = this.defaults.chat_model || 'muse-spark';
    const enhP = this.defaults.enhance_provider_id || 'builtin_muse';
    const enhM = this.defaults.enhance_model || 'muse-spark';

    root.innerHTML = `
      <div class="llm-defaults-bar">
        <div class="form-group" style="margin:0">
          <label>💬 默认对话导演模型</label>
          <div style="display:flex;gap:6px">
            <select data-role="defChatProv" onchange="PromptStudio._onDefProvChange('Chat', '${esc(targetId)}')">
              ${enabledProvs.map(p => `<option value="${esc(p.id)}" ${p.id === chatP ? 'selected' : ''}>${esc(p.name)}</option>`).join('')}
            </select>
            <select data-role="defChatModel">${buildModelOpts(chatP, chatM)}</select>
          </div>
        </div>
        <div class="form-group" style="margin:0">
          <label>✨ 默认「一键扩写 / 五维优化 / AI 纠错」模型</label>
          <div style="display:flex;gap:6px">
            <select data-role="defEnhProv" onchange="PromptStudio._onDefProvChange('Enh', '${esc(targetId)}')">
              ${enabledProvs.map(p => `<option value="${esc(p.id)}" ${p.id === enhP ? 'selected' : ''}>${esc(p.name)}</option>`).join('')}
            </select>
            <select data-role="defEnhModel">${buildModelOpts(enhP, enhM)}</select>
          </div>
        </div>
        <div style="display:flex;align-items:flex-end;gap:6px">
          <button type="button" class="btn-primary btn-sm" onclick="PromptStudio.saveDefaults('${esc(targetId)}')">保存默认模型分配</button>
          <button type="button" class="btn-ghost btn-sm" onclick="PromptStudio.openProviderModal(null, '${esc(targetId)}')">＋ 新增外部 API</button>
        </div>
      </div>

      <div class="llm-prov-grid">
        ${this.providers.map(p => `
          <div class="llm-prov-card">
            <div class="llm-prov-head">
              <span class="llm-prov-name">${p.builtin ? '🛡 ' : '🤖 '}${esc(p.name)}</span>
              <span class="llm-proto-tag">${esc(p.protocol)}</span>
            </div>
            <div class="mono text-muted" style="font-size:11px;word-break:break-all">${esc(p.base_url)}</div>
            <div class="text-muted" style="font-size:11px">密钥：${esc(p.api_key_masked || '未设置（本地模型可空）')}${p.use_proxy ? ' · 走前置代理' : ''}</div>
            <div class="llm-model-tags">
              ${(p.models || []).slice(0, 8).map(m => `<span class="llm-model-tag">${esc(m)}</span>`).join('')}
              ${(p.models || []).length > 8 ? `<span class="llm-model-tag">+${p.models.length - 8}</span>` : ''}
            </div>
            ${p.builtin ? `<div class="hint" style="margin-top:auto">${esc(p.note || '')}</div>` : `
              <div class="llm-prov-ops">
                <button type="button" class="btn-ghost btn-xs" onclick="PromptStudio.testProvider(${escJsAttr(p.id)})">⚡ 测速</button>
                <button type="button" class="btn-ghost btn-xs" onclick="PromptStudio.fetchAndAppendModels(${escJsAttr(p.id)}, '${esc(targetId)}')">🔄 拉取模型</button>
                <button type="button" class="btn-ghost btn-xs" onclick="PromptStudio.openProviderModal(${escJsAttr(p.id)}, '${esc(targetId)}')">✎ 编辑/加模型</button>
                <button type="button" class="btn-danger btn-xs" onclick="PromptStudio.deleteProvider(${escJsAttr(p.id)}, '${esc(targetId)}')">删除</button>
              </div>`}
          </div>`).join('')}
      </div>`;
  },

  _onDefProvChange(kind, targetId = 'llmProvidersRoot') {
    const root = $(targetId) || document;
    const pSel = root.querySelector(`[data-role="def${kind}Prov"]`);
    const mSel = root.querySelector(`[data-role="def${kind}Model"]`);
    if (!pSel || !mSel) return;
    const p = this.providers.find(x => x.id === pSel.value);
    const list = (p && p.models && p.models.length) ? p.models : ['muse-spark'];
    mSel.innerHTML = list.map(m => `<option value="${esc(m)}">${esc(m)}</option>`).join('');
  },

  async saveDefaults(targetId = 'llmProvidersRoot') {
    const root = $(targetId) || document;
    const payload = {
      chat_provider_id: root.querySelector('[data-role="defChatProv"]')?.value || 'builtin_muse',
      chat_model: root.querySelector('[data-role="defChatModel"]')?.value || 'muse-spark',
      enhance_provider_id: root.querySelector('[data-role="defEnhProv"]')?.value || 'builtin_muse',
      enhance_model: root.querySelector('[data-role="defEnhModel"]')?.value || 'muse-spark',
    };
    try {
      await api('/admin/llm/defaults', { method: 'PUT', body: JSON.stringify(payload) });
      await this.loadMeta(true);
      if ($('llmProvidersRoot')) await this.renderSettingsProviders('llmProvidersRoot');
      if (targetId !== 'llmProvidersRoot' && $(targetId)) await this.renderSettingsProviders(targetId);
      toast('✓ 默认对话与自动优化模型已更新', 'ok');
    } catch (e) {
      toast('保存失败：' + e.message, 'bad');
    }
  },

  openProvidersQuickModal() {
    openModal({
      title: '🤖 外部大模型 API 与多模型管理',
      wide: true,
      body: `<div id="llmModalProvidersRoot"><div class="hint">加载中…</div></div>`,
      footer: `<button type="button" class="btn-primary" data-close>完成</button>`,
      onMount: (ov, closeFn) => {
        ov.querySelector('[data-close]').onclick = closeFn;
        this.renderSettingsProviders('llmModalProvidersRoot');
      },
    });
  },

  openProviderModal(pid = null, refreshTargetId = 'llmProvidersRoot') {
    const existing = pid ? this.providers.find(x => x.id === pid) : null;
    const presetsHtml = !existing ? `
      <div class="hint mb-1">点击一键填入常见厂商模板：</div>
      <div class="llm-preset-strip">
        ${this.presets.map((pr, idx) =>
          `<button type="button" class="llm-preset-chip" data-preset="${idx}">${esc(pr.name)}</button>`
        ).join('')}
      </div>` : '';

    openModal({
      title: existing ? `编辑外部 API · ${existing.name}` : '新增外部大模型 API 渠道',
      body: `
        ${presetsHtml}
        <div class="form-row">
          <div class="form-group" style="flex:1.4">
            <label>渠道名称</label>
            <input type="text" id="llmInName" value="${esc(existing?.name || '')}" placeholder="例如：DeepSeek 官方 / 我的中转站">
          </div>
          <div class="form-group" style="flex:1">
            <label>接口协议</label>
            <select id="llmInProto">
              <option value="openai" ${(existing?.protocol || 'openai') === 'openai' ? 'selected' : ''}>OpenAI 兼容 (/v1/chat/completions)</option>
              <option value="anthropic" ${existing?.protocol === 'anthropic' ? 'selected' : ''}>Anthropic Claude 原生 (/v1/messages)</option>
              <option value="gemini" ${existing?.protocol === 'gemini' ? 'selected' : ''}>Google Gemini 原生</option>
            </select>
          </div>
        </div>
        <div class="form-group mt-2">
          <label>API Base URL</label>
          <input type="text" id="llmInBase" class="mono" value="${esc(existing?.base_url || '')}" placeholder="https://api.deepseek.com/v1">
        </div>
        <div class="form-group mt-2">
          <label>API Key ${existing ? '（留空保持原密钥不变，本地 Ollama 可留空）' : '（本地 Ollama 可留空）'}</label>
          <input type="password" id="llmInKey" autocomplete="new-password" placeholder="${existing ? esc(existing.api_key_masked || '已设置') : 'sk-...'}">
        </div>
        <div class="form-group mt-2">
          <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:4px">
            <label style="margin:0">可用模型列表（每行一个或逗号分隔，支持自由添加任意新模型）</label>
            <button type="button" class="btn-ghost btn-xs" id="llmBtnProbeModels">🔄 立即拉取远程模型</button>
          </div>
          <textarea id="llmInModels" rows="4" class="mono" placeholder="deepseek-chat&#10;deepseek-reasoner&#10;gpt-4o">${esc((existing?.models || []).join('\n'))}</textarea>
        </div>
        <div class="ab-toggle-row mt-2">
          <label class="ab-check"><input type="checkbox" id="llmInVision" ${existing ? (existing.supports_vision ? 'checked' : '') : 'checked'}><span>支持多模态看图反推（Vision）</span></label>
          <label class="ab-check"><input type="checkbox" id="llmInProxy" ${existing?.use_proxy ? 'checked' : ''}><span>走全局前置代理</span></label>
        </div>`,
      footer: `
        <button type="button" class="btn-ghost" data-no>取消</button>
        <button type="button" class="btn-primary" data-yes>${existing ? '保存修改' : '添加渠道'}</button>`,
      onMount: (ov, closeFn) => {
        ov.querySelectorAll('[data-preset]').forEach(btn => {
          btn.onclick = () => {
            const pr = this.presets[Number(btn.dataset.preset)];
            if (!pr) return;
            ov.querySelector('#llmInName').value = pr.name;
            ov.querySelector('#llmInProto').value = pr.protocol;
            ov.querySelector('#llmInBase').value = pr.base_url;
            ov.querySelector('#llmInModels').value = (pr.models || []).join('\n');
          };
        });
        const probeBtn = ov.querySelector('#llmBtnProbeModels');
        if (probeBtn) {
          probeBtn.onclick = async () => {
            const bu = (ov.querySelector('#llmInBase').value || '').trim();
            if (!bu) return toast('请先填写 API Base URL', 'warn');
            probeBtn.disabled = true;
            probeBtn.textContent = '拉取中…';
            try {
              const r = await api('/admin/llm/probe-models', {
                method: 'POST',
                body: JSON.stringify({
                  provider_id: existing?.id || '',
                  protocol: ov.querySelector('#llmInProto').value,
                  base_url: bu,
                  api_key: (ov.querySelector('#llmInKey').value || '').trim(),
                  use_proxy: ov.querySelector('#llmInProxy').checked,
                }),
              });
              const cur = (ov.querySelector('#llmInModels').value || '').split(/[\n,;]+/).map(s => s.trim()).filter(Boolean);
              const merged = Array.from(new Set([...cur, ...(r.models || [])]));
              ov.querySelector('#llmInModels').value = merged.join('\n');
              toast(`✓ 已拉取 ${r.count || (r.models || []).length} 个可用模型`, 'ok');
            } catch (e) {
              toast('拉取模型失败：' + e.message, 'bad');
            } finally {
              probeBtn.disabled = false;
              probeBtn.textContent = '🔄 立即拉取远程模型';
            }
          };
        }
        ov.querySelector('[data-no]').onclick = closeFn;
        ov.querySelector('[data-yes]').onclick = async () => {
          const payload = {
            name: (ov.querySelector('#llmInName').value || '').trim(),
            protocol: ov.querySelector('#llmInProto').value,
            base_url: (ov.querySelector('#llmInBase').value || '').trim(),
            api_key: (ov.querySelector('#llmInKey').value || '').trim(),
            models: ov.querySelector('#llmInModels').value || '',
            supports_vision: ov.querySelector('#llmInVision').checked,
            use_proxy: ov.querySelector('#llmInProxy').checked,
          };
          try {
            if (existing) {
              await api(`/admin/llm/providers/${encodeURIComponent(existing.id)}`, {
                method: 'PUT',
                body: JSON.stringify(payload),
              });
              toast('✓ API 渠道配置已更新', 'ok');
            } else {
              await api('/admin/llm/providers', {
                method: 'POST',
                body: JSON.stringify(payload),
              });
              toast('✓ 已添加外部大模型 API', 'ok');
            }
            closeFn();
            await this.loadMeta(true);
            if ($(refreshTargetId)) await this.renderSettingsProviders(refreshTargetId);
            if ($('llmProvidersRoot') && refreshTargetId !== 'llmProvidersRoot') {
              await this.renderSettingsProviders('llmProvidersRoot');
            }
          } catch (e) {
            toast('保存失败：' + e.message, 'bad');
          }
        };
      },
    });
  },

  async fetchAndAppendModels(pid, refreshTargetId = 'llmProvidersRoot') {
    toast('正在从远程 API 拉取可用模型列表…', 'ok');
    try {
      const r = await api(`/admin/llm/providers/${encodeURIComponent(pid)}/fetch-models`, { method: 'POST' });
      const fetched = r.models || [];
      if (!fetched.length) return toast('远程接口未返回任何模型', 'warn');
      const existing = this.providers.find(x => x.id === pid);
      const merged = Array.from(new Set([...(existing?.models || []), ...fetched]));
      await api(`/admin/llm/providers/${encodeURIComponent(pid)}`, {
        method: 'PUT',
        body: JSON.stringify({ models: merged }),
      });
      await this.loadMeta(true);
      if ($(refreshTargetId)) await this.renderSettingsProviders(refreshTargetId);
      toast(`✓ 成功拉取并同步 ${fetched.length} 个模型`, 'ok');
    } catch (e) {
      toast('拉取模型失败：' + e.message, 'bad');
    }
  },

  async testProvider(pid) {
    toast('正在测试外部 API 连通性…', 'ok');
    try {
      const r = await api(`/admin/llm/providers/${encodeURIComponent(pid)}/test`, {
        method: 'POST',
        body: JSON.stringify({}),
      });
      toast(`✓ 连通正常（${r.latency_ms}ms · ${r.model || ''}）：${r.reply || 'OK'}`, 'ok');
    } catch (e) {
      toast('连通性测试失败：' + e.message, 'bad');
    }
  },

  async deleteProvider(pid, refreshTargetId = 'llmProvidersRoot') {
    const ok = await confirmDialog('确认删除该外部 API 渠道配置吗？', { title: '删除外部 API', danger: true });
    if (!ok) return;
    try {
      await api(`/admin/llm/providers/${encodeURIComponent(pid)}`, { method: 'DELETE' });
      await this.loadMeta(true);
      if ($(refreshTargetId)) await this.renderSettingsProviders(refreshTargetId);
      toast('已删除外部 API 渠道', 'ok');
    } catch (e) {
      toast('删除失败：' + e.message, 'bad');
    }
  },
};

document.addEventListener('DOMContentLoaded', () => {
  if (typeof PromptStudio !== 'undefined' && PromptStudio._bindGlobalShortcut) {
    PromptStudio._bindGlobalShortcut();
  }
});
});
