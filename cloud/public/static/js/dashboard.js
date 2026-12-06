/* ============================================
   Dashboard - API 网关、快捷接入、多模态在线调试台与调度总览
   ============================================ */

const Dashboard = {
  overview: null,
  snippetLang: 'curl',
  pgMode: 'chat',
  chatHistory: [],
  chatBusy: false,
  refImages: { image: null, video: null }, // { name, dataUrl }
  pgPollTimer: null,

  async load(silent = false, forceSync = false) {
    try {
      const [statusRes, overviewRes, lifecycleRes] = await Promise.allSettled([
        api(forceSync ? '/admin/status?sync=1' : '/admin/status'),
        api('/admin/api-overview'),
        api('/admin/cookies/lifecycle?compact=1'),
      ]);
      if (statusRes.status === 'rejected') throw statusRes.reason;
      const d = statusRes.value;
      State.lastStatusRefreshAt = Date.now();
      State.accounts = d.accounts || [];
      State.stats = d.stats || {};
      State.activeId = d.active_account_id || (State.accounts.find(a => a.active) || {}).id || null;
      State.openBrowsers = d.open_browsers || {};
      State.guiAvailable = d.gui_available !== false;
      State.legacySources = d.legacy_sources || [];
      State.conservativeMode = Boolean(d.conservative_mode);
      this.overview = overviewRes.status === 'fulfilled' ? overviewRes.value : null;
      this.cookieLifecycle = lifecycleRes.status === 'fulfilled' ? lifecycleRes.value : null;

      this.renderStats(d);
      this.renderPills(d);
      this.renderGatewayConnect();
      this.renderRecentCalls();
      this.renderAntibanConfig();
      this.renderCookieLifecycle();
      this.renderActiveSelect();
      this.renderQuotaCards();
      this.updateNavBadge();
      return true;
    } catch (e) {
      if (State.authOK === false) renderAuthGate();
      else if (!silent) toast('加载失败：' + e.message, 'bad');
      return false;
    }
  },

  renderStats(d) {
    const st = State.stats;
    const tel = (this.overview && this.overview.telemetry) || {};
    const q = (this.overview && this.overview.queue) || {};
    const openCount = Object.keys(State.openBrowsers || {}).length;

    $('dashStats').innerHTML = `
      <div class="stat-card ok">
        <div class="stat-label">可用账号</div>
        <div class="stat-value">${st.healthy ?? 0} <span style="font-size:14px;color:var(--text-muted);font-weight:600">/ ${st.total ?? 0}</span></div>
        <div class="stat-sub">${st.enabled ?? 0} 个启用 · ${st.pending ?? 0} 个待登录</div>
      </div>
      <div class="stat-card">
        <div class="stat-label">API 调用次数</div>
        <div class="stat-value">${tel.total ?? 0}</div>
        <div class="stat-sub">成功率 ${tel.success_rate ?? 100}% · 均耗时 ${tel.avg_ms ? (tel.avg_ms / 1000).toFixed(1) + 's' : '—'}</div>
      </div>
      <div class="stat-card ${q.active ? 'warn' : ''}">
        <div class="stat-label">生成任务队列</div>
        <div class="stat-value">${q.active ?? 0} <span style="font-size:13px;color:var(--text-muted);font-weight:600">运行中</span></div>
        <div class="stat-sub">已完成 ${q.completed ?? 0} · 失败 ${q.failed ?? 0}</div>
      </div>
      <div class="stat-card">
        <div class="stat-label">独立浏览器 / 媒体</div>
        <div class="stat-value">${openCount} <span style="font-size:13px;color:var(--text-muted);font-weight:600">窗口</span></div>
        <div class="stat-sub">媒体资产 ${d.media_count ?? 0} 个</div>
      </div>`;
  },

  renderPills(d) {
    const cons = $('pillConservative');
    if (cons) {
      cons.innerHTML = d.conservative_mode
        ? '<span class="led"></span>低风控保守模式'
        : '<span class="led warn"></span>常规保活模式';
    }
    $('pillBrowser').innerHTML = d.browser_running
      ? '<span class="led"></span>API 浏览器运行中'
      : '<span class="led off"></span>API 浏览器空闲';
  },

  /* ===== 快捷接入与代码模板 ===== */
  getBaseUrl() {
    if (this.overview && this.overview.base_url) return this.overview.base_url;
    return location.origin + '/v1';
  },

  renderGatewayConnect() {
    const base = this.getBaseUrl();
    const baseEl = $('gwBaseUrl');
    const keyEl = $('gwApiKey');
    if (baseEl) baseEl.value = base;
    if (keyEl) keyEl.value = State.key || '';

    const models = (this.overview && this.overview.models) || [
      { id: 'muse-spark' }, { id: 'muse-image' }, { id: 'muse-video' },
    ];
    const chipsBox = $('gwModelChips');
    if (chipsBox) {
      chipsBox.innerHTML = '<span class="text-muted" style="font-size:11.5px">可用模型（点击复制）：</span>' +
        models.map(m => `<button type="button" class="badge info" style="cursor:pointer;border:none" onclick="Accounts.copyText(${escJsAttr(m.id)},${escJsAttr('模型名 ' + m.id + ' 已复制')})">${esc(m.id)}</button>`).join('');
    }
    this.renderSnippet();
  },

  buildSnippet(lang) {
    const base = this.getBaseUrl();
    const keyPlaceholder = State.key ? State.key : 'YOUR_MUSE_API_KEY';
    if (lang === 'python') {
      return `from openai import OpenAI\n\nclient = OpenAI(\n    base_url="${base}",\n    api_key="${keyPlaceholder}",\n)\n\nresp = client.chat.completions.create(\n    model="muse-spark",\n    messages=[{"role": "user", "content": "你好，介绍一下你自己"}],\n    stream=True,\n)\nfor chunk in resp:\n    print(chunk.choices[0].delta.content or "", end="", flush=True)`;
    }
    if (lang === 'node') {
      return `import OpenAI from "openai";\n\nconst client = new OpenAI({\n  baseURL: "${base}",\n  apiKey: "${keyPlaceholder}",\n});\n\nconst res = await client.chat.completions.create({\n  model: "muse-spark",\n  messages: [{ role: "user", content: "Hello Muse!" }],\n});\nconsole.log(res.choices[0].message.content);`;
    }
    if (lang === 'client') {
      return `# Cherry Studio / Open WebUI / Cline 通用配置\nAPI 地址 (Base URL): ${base}\nAPI 密钥 (API Key):  ${keyPlaceholder}\n模型名称:            muse-spark（对话） / muse-image（生图） / muse-video（视频）\n\n# Codex CLI (~/.codex/config.toml)\n[model_providers.muse]\nname = "Muse Hub"\nbase_url = "${base}"\nwire_api = "responses"`;
    }
    return `curl -sS "${base}/chat/completions" \\\n  -H "Authorization: Bearer ${keyPlaceholder}" \\\n  -H "Content-Type: application/json" \\\n  -d '{"model":"muse-spark","stream":true,"messages":[{"role":"user","content":"你好"}]}'`;
  },

  renderSnippet() {
    const pre = $('gwCodePre');
    if (!pre) return;
    // 页面展示时对 Key 做脱敏掩码，点击一键复制时复制完整可用代码
    const maskedKey = State.key ? (State.key.slice(0, 8) + '••••••••') : 'YOUR_MUSE_API_KEY';
    const raw = this.buildSnippet(this.snippetLang);
    pre.textContent = State.key ? raw.split(State.key).join(maskedKey) : raw;
  },

  copySnippet() {
    const code = this.buildSnippet(this.snippetLang);
    Accounts.copyText(code, '完整接入代码已复制（含当前 API Key）', true);
  },

  toggleGwKey() {
    const el = $('gwApiKey');
    const btn = $('gwToggleKeyBtn');
    if (!el || !btn) return;
    const showing = el.type === 'text';
    el.type = showing ? 'password' : 'text';
    btn.textContent = showing ? '显示' : '隐藏';
  },

  copyField(id, tip) {
    const el = $(id);
    if (!el || !el.value) return toast('无可复制内容', 'warn');
    Accounts.copyText(el.value, tip, id === 'gwApiKey');
  },

  /* ===== 最近调用流水 ===== */
  renderRecentCalls() {
    const box = $('gwRecentCalls');
    const badge = $('gwTelemetryBadge');
    if (!box) return;
    const tel = (this.overview && this.overview.telemetry) || {};
    const list = tel.recent || [];
    if (badge) badge.textContent = `${tel.total ?? 0} 次调用 · ${tel.success_rate ?? 100}% 成功`;
    if (!list.length) {
      box.innerHTML = '<div class="text-muted" style="font-size:12px">尚无调用记录，可用上方调试台或外部客户端发起一次请求</div>';
      return;
    }
    box.innerHTML = list.slice(0, 12).map(it => `
      <div class="gw-recent-row">
        <div style="display:flex;align-items:center;gap:6px;min-width:0;flex:1">
          <span class="badge ${it.ok ? 'ok' : 'bad'}" style="padding:1px 6px;font-size:10px">${it.ok ? 'OK' : 'ERR'}</span>
          <span class="mono" style="font-weight:700">${esc(it.endpoint)}</span>
          <span class="text-muted ellip" style="flex:1" title="${esc(it.error || it.prompt)}">${esc(it.error || it.prompt || it.model)}</span>
        </div>
        <div class="mono text-muted" style="flex-shrink:0;font-size:11px">
          ${it.elapsed_ms ? (it.elapsed_ms / 1000).toFixed(1) + 's' : '—'} · ${ago(it.ts)}
        </div>
      </div>`).join('');
  },

  renderAntibanConfig() {
    const ab = (this.overview && this.overview.antiban) || null;
    if (!ab) return;
    if ($('abBrowserMutex')) $('abBrowserMutex').checked = ab.browser_mutex !== false;
    if ($('abSkipWarmup')) $('abSkipWarmup').checked = ab.skip_warmup_api !== false;
    if ($('abPreflightIp')) $('abPreflightIp').checked = ab.preflight_ip_check !== false;
    if ($('abMacosNotify')) $('abMacosNotify').checked = ab.macos_notifications !== false;
    if ($('abSmartQuota')) $('abSmartQuota').checked = ab.smart_quota_routing !== false;
    if ($('abSameProxyOne')) $('abSameProxyOne').checked = ab.same_proxy_one_per_cycle !== false;
    if ($('abNativeChat')) $('abNativeChat').checked = ab.native_protocol_chat !== false;
    if ($('abDelayMin')) $('abDelayMin').value = ab.human_delay_min ?? 3;
    if ($('abDelayMax')) $('abDelayMax').value = ab.human_delay_max ?? 6;
    if ($('abMaxHour')) $('abMaxHour').value = ab.max_calls_per_hour ?? 30;
    if ($('abCdThreshold')) $('abCdThreshold').value = ab.cooldown_threshold ?? 2;
    if ($('abCdMins')) $('abCdMins').value = ab.cooldown_minutes ?? 30;
    if ($('abStickyTtl')) $('abStickyTtl').value = ab.sticky_session_ttl ?? 600;
    if ($('abKeepaliveMin')) $('abKeepaliveMin').value = ab.keepalive_interval_min ?? 15;
  },

  async saveAntibanConfig() {
    const payload = {
      browser_mutex: Boolean($('abBrowserMutex')?.checked),
      skip_warmup_api: Boolean($('abSkipWarmup')?.checked),
      preflight_ip_check: Boolean($('abPreflightIp')?.checked),
      macos_notifications: Boolean($('abMacosNotify')?.checked),
      smart_quota_routing: Boolean($('abSmartQuota')?.checked),
      same_proxy_one_per_cycle: Boolean($('abSameProxyOne')?.checked),
      native_protocol_chat: Boolean($('abNativeChat')?.checked),
      human_delay_min: Number($('abDelayMin')?.value ?? 3),
      human_delay_max: Number($('abDelayMax')?.value ?? 6),
      max_calls_per_hour: Number($('abMaxHour')?.value ?? 30),
      cooldown_threshold: Number($('abCdThreshold')?.value ?? 2),
      cooldown_minutes: Number($('abCdMins')?.value ?? 30),
      sticky_session_ttl: Number($('abStickyTtl')?.value ?? 600),
      keepalive_interval_min: Number($('abKeepaliveMin')?.value ?? 15),
    };
    try {
      const r = await api('/admin/antiban/config', {
        method: 'POST',
        body: JSON.stringify(payload),
      });
      if (this.overview) this.overview.antiban = r.config;
      toast('✓ 防封护盾策略已保存生效', 'ok');
    } catch (e) {
      toast('保存失败：' + e.message, 'bad');
    }
  },

  /* ===== 多模态 API 在线调试台 ===== */
  setPgMode(mode) {
    this.pgMode = mode;
    $$('#pgModeSeg button[data-mode]').forEach(b => b.classList.toggle('on', b.dataset.mode === mode));
    if ($('pgChatPane')) $('pgChatPane').hidden = mode !== 'chat';
    if ($('pgImagePane')) $('pgImagePane').hidden = mode !== 'image';
    if ($('pgVideoPane')) $('pgVideoPane').hidden = mode !== 'video';
  },

  openPlaygroundWithRef(mode, imageUrl, label = '媒体库图片') {
    goPage('dashboard');
    history.replaceState({}, '', '#dashboard');
    this.setPgMode(mode);
    // 将媒体库相对路径转成绝对/base64，优先抓取成 dataURL 避免鉴权/外链限制
    fetch(imageUrl).then(r => r.blob()).then(blob => {
      const reader = new FileReader();
      reader.onload = () => {
        this.refImages[mode] = { name: label, dataUrl: reader.result };
        this.renderRefPreview(mode);
        const card = $('apiPlaygroundCard');
        if (card) card.scrollIntoView({ behavior: 'smooth', block: 'start' });
        toast(`✓ 已将「${label}」载入为参考图`, 'ok');
      };
      reader.readAsDataURL(blob);
    }).catch(() => toast('载入参考图失败', 'bad'));
  },

  onRefFileChange(mode, input) {
    const file = input.files && input.files[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      this.refImages[mode] = { name: file.name, dataUrl: reader.result };
      this.renderRefPreview(mode);
    };
    reader.readAsDataURL(file);
    input.value = '';
  },

  clearRef(mode) {
    this.refImages[mode] = null;
    this.renderRefPreview(mode);
  },

  renderRefPreview(mode) {
    const el = $(mode === 'image' ? 'pgImgRefPreview' : 'pgVidRefPreview');
    if (!el) return;
    const ref = this.refImages[mode];
    if (!ref) {
      el.hidden = true;
      el.innerHTML = '';
      return;
    }
    el.hidden = false;
    el.innerHTML = `<img src="${ref.dataUrl}" alt=""><span>${esc(ref.name.slice(0, 22))}</span><button type="button" class="btn-ghost btn-xs" style="padding:0 5px" onclick="Dashboard.clearRef('${mode}')">×</button>`;
  },

  renderChatLog() {
    const box = $('pgChatLog');
    if (!box) return;
    if (!this.chatHistory.length) {
      box.innerHTML = '<div class="pg-empty">输入任意问题点击发送，即可通过 <code>/v1/chat/completions</code> 实时流式测试网关连通性与回复速度。</div>';
      return;
    }
    box.innerHTML = this.chatHistory.map(m => `
      <div class="pg-msg ${esc(m.role)}">
        <div>${esc(m.content || (m.streaming ? '思考中…' : ''))}</div>
        ${m.meta ? `<div class="pg-msg-meta">${esc(m.meta)}</div>` : ''}
      </div>`).join('');
    box.scrollTop = box.scrollHeight;
  },

  clearChat() {
    if (this.chatBusy) return toast('请等待当前回复完成', 'warn');
    this.chatHistory = [];
    this.renderChatLog();
  },

  async sendChat() {
    if (this.chatBusy) return;
    const inp = $('pgChatInput');
    const btn = $('pgChatSendBtn');
    const text = (inp && inp.value || '').trim();
    if (!text) return toast('请输入测试消息', 'warn');

    const msgs = this.chatHistory
      .filter(m => m.role === 'user' || m.role === 'assistant')
      .map(m => ({ role: m.role, content: m.content }));
    msgs.push({ role: 'user', content: text });

    this.chatHistory.push({ role: 'user', content: text });
    const assistantMsg = { role: 'assistant', content: '', streaming: true, meta: '流式接收中…' };
    this.chatHistory.push(assistantMsg);
    if (inp) inp.value = '';
    this.chatBusy = true;
    if (btn) { btn.disabled = true; btn.textContent = '生成中…'; }
    this.renderChatLog();

    const t0 = performance.now();
    try {
      const headers = { 'Content-Type': 'application/json' };
      if (State.key) headers['Authorization'] = 'Bearer ' + State.key;
      const resp = await fetch('/v1/chat/completions', {
        method: 'POST',
        headers,
        body: JSON.stringify({ model: 'muse-spark', stream: true, messages: msgs }),
      });
      if (!resp.ok) {
        const errTxt = await resp.text();
        let errMsg = errTxt;
        try { const j = JSON.parse(errTxt); errMsg = j.detail || j.error?.message || errTxt; } catch (e) {}
        throw new Error(errMsg || ('HTTP ' + resp.status));
      }
      const reader = resp.body.getReader();
      const decoder = new TextDecoder('utf-8');
      let buf = '';
      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += decoder.decode(value, { stream: true });
        const lines = buf.split('\n');
        buf = lines.pop() || '';
        for (const raw of lines) {
          const ln = raw.trim();
          if (!ln.startsWith('data:')) continue;
          const payload = ln.slice(5).trim();
          if (!payload || payload === '[DONE]') continue;
          try {
            const obj = JSON.parse(payload);
            if (obj.error) throw new Error(obj.error.message || JSON.stringify(obj.error));
            const delta = obj.choices && obj.choices[0] && obj.choices[0].delta && obj.choices[0].delta.content;
            if (delta) {
              assistantMsg.content += delta;
              this.renderChatLog();
            }
          } catch (e) {
            if (e instanceof SyntaxError) continue;
            throw e;
          }
        }
      }
      const sec = ((performance.now() - t0) / 1000).toFixed(1);
      assistantMsg.streaming = false;
      assistantMsg.meta = `muse-spark · 耗时 ${sec}s`;
      this.renderChatLog();
      api('/admin/api-overview').then(ov => { this.overview = ov; this.renderRecentCalls(); }).catch(() => {});
    } catch (e) {
      assistantMsg.role = 'error';
      assistantMsg.streaming = false;
      assistantMsg.content = '调用失败：' + e.message;
      assistantMsg.meta = '';
      this.renderChatLog();
    } finally {
      this.chatBusy = false;
      if (btn) { btn.disabled = false; btn.textContent = '发送对话'; }
    }
  },

  async runImage() {
    const prompt = ($('pgImgPrompt')?.value || '').trim();
    if (!prompt) return toast('请输入生图提示词', 'warn');
    const ratio = $('pgImgRatio')?.value || '';
    const ref = this.refImages.image;
    const btn = $('pgImgRunBtn');
    const box = $('pgImgResult');
    if (btn) { btn.disabled = true; btn.textContent = '提交中…'; }
    if (box) { box.hidden = false; box.innerHTML = '<div class="hint" style="margin:0">正在提交异步生图任务…</div>'; }

    try {
      const payload = { prompt, model: 'muse-image', async: true };
      if (ratio) payload.aspect_ratio = ratio;
      if (ref && ref.dataUrl) payload.images = [ref.dataUrl];
      const endpoint = (ref && ref.dataUrl) ? '/v1/images/edits' : '/v1/images/tasks';
      const task = await api(endpoint, { method: 'POST', body: JSON.stringify(payload) });
      const tid = task.task_id || task.id;
      toast(`✓ 生图任务已入队 (${tid})`, 'ok');
      this.pollPlaygroundTask('image', tid, box, btn, '提交生图任务');
    } catch (e) {
      if (box) box.innerHTML = `<div class="hint" style="margin:0;color:var(--danger)">提交失败：${esc(e.message)}</div>`;
      if (btn) { btn.disabled = false; btn.textContent = '提交生图任务'; }
      toast('生图失败：' + e.message, 'bad');
    }
  },

  async runVideo() {
    const prompt = ($('pgVidPrompt')?.value || '').trim();
    if (!prompt) return toast('请输入视频生成提示词', 'warn');
    const ref = this.refImages.video;
    const btn = $('pgVidRunBtn');
    const box = $('pgVidResult');
    if (btn) { btn.disabled = true; btn.textContent = '提交中…'; }
    if (box) { box.hidden = false; box.innerHTML = '<div class="hint" style="margin:0">正在提交视频生成任务…</div>'; }

    try {
      const payload = { prompt, model: 'muse-video' };
      if (ref && ref.dataUrl) payload.images = [ref.dataUrl];
      const task = await api('/v1/videos', { method: 'POST', body: JSON.stringify(payload) });
      const tid = task.task_id || task.id;
      toast(`✓ 视频任务已入队 (${tid})`, 'ok');
      this.pollPlaygroundTask('video', tid, box, btn, '提交视频任务');
    } catch (e) {
      if (box) box.innerHTML = `<div class="hint" style="margin:0;color:var(--danger)">提交失败：${esc(e.message)}</div>`;
      if (btn) { btn.disabled = false; btn.textContent = '提交视频任务'; }
      toast('视频提交失败：' + e.message, 'bad');
    }
  },

  pollPlaygroundTask(kind, tid, box, btn, resetText) {
    if (this.pgPollTimer) clearInterval(this.pgPollTimer);
    const pollUrl = kind === 'video' ? `/v1/videos/${tid}` : `/v1/images/tasks/${tid}`;
    const tick = async () => {
      try {
        const st = await api(pollUrl);
        const pct = st.progress ?? 10;
        if (st.status === 'completed') {
          clearInterval(this.pgPollTimer);
          this.pgPollTimer = null;
          if (btn) { btn.disabled = false; btn.textContent = resetText; }
          const url = st.url || (st.data && st.data[0] && st.data[0].url) || (st.video && st.video.url) || '';
          const fname = (st.result && st.result.filename) || '';
          const localUrl = fname ? ('/v1/media/' + encodeURIComponent(fname)) : url;
          if (box) {
            box.innerHTML = `
              <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:8px;flex-wrap:wrap">
                <span class="badge ok">✓ 生成完成${st.elapsed ? ` · ${Number(st.elapsed).toFixed(1)}s` : ''}</span>
                <div style="display:flex;gap:6px">
                  ${localUrl ? `<a class="btn-ghost btn-xs" href="${esc(localUrl)}" download="${esc(fname || 'muse-output')}" style="text-decoration:none">下载</a>` : ''}
                  <button type="button" class="btn-ghost btn-xs" onclick="goPage('media')">去媒体库查看</button>
                </div>
              </div>
              ${kind === 'video'
                ? `<video src="${esc(localUrl)}" controls autoplay></video>`
                : `<img src="${esc(localUrl)}" alt="生成结果">`}`;
          }
          toast('✓ 生成完成，已自动存入媒体库', 'ok');
          this.load();
        } else if (st.status === 'failed' || st.status === 'interrupted') {
          clearInterval(this.pgPollTimer);
          this.pgPollTimer = null;
          if (btn) { btn.disabled = false; btn.textContent = resetText; }
          if (box) box.innerHTML = `<div class="hint" style="margin:0;color:var(--danger)">生成失败：${esc(st.error || st.status)}</div>`;
          toast('任务失败：' + (st.error || st.status), 'bad');
        } else if (box) {
          box.innerHTML = `
            <div style="display:flex;justify-content:space-between;align-items:center;font-size:12px;margin-bottom:6px">
              <span>⏳ ${st.status === 'queued' ? '排队中…' : '正在生成…'} (${pct}%)</span>
              <button type="button" class="btn-ghost btn-xs" onclick="goPage('tasks')">去任务页查看</button>
            </div>
            <div class="task-progress"><div class="task-progress-fill" style="width:${pct}%"></div></div>`;
        }
      } catch (e) {
        clearInterval(this.pgPollTimer);
        this.pgPollTimer = null;
        if (btn) { btn.disabled = false; btn.textContent = resetText; }
      }
    };
    tick();
    this.pgPollTimer = setInterval(tick, 2500);
  },

  renderActiveSelect() {
    const sel = $('activeSel');
    if (!sel) return;
    const opts = ['<option value="">🔄 自动轮转（按 LRU 均衡分配）</option>'];
    State.accounts.forEach(a => {
      if (a.pending) return;
      const dis = !a.enabled ? ' disabled' : '';
      const q = (a.quota && a.quota.found && a.quota.weekly_used_pct != null)
        ? ' · 已用 ' + a.quota.weekly_used_pct + '%' : '';
      const tail = a.enabled ? q : '（已禁用）';
      const sel2 = a.id === State.activeId ? ' selected' : '';
      opts.push(`<option value="${esc(a.id)}"${dis}${sel2}>${esc(a.label)}${tail}</option>`);
    });
    sel.innerHTML = opts.join('');
    sel.value = State.activeId || '';

    const mode = $('pillMode');
    if (State.activeId) {
      const act = State.accounts.find(a => a.id === State.activeId);
      mode.innerHTML = '<span class="led warn"></span>指定 API 主号';
      $('activeHint').innerHTML =
        `🎯 当前指定 <b>${esc(act?.label || '')}</b> 为 API 主号：所有 /v1 请求都会优先走这个账号（想恢复轮转请在上方切回自动轮转）。`;
    } else {
      mode.innerHTML = '<span class="led"></span>自动轮转';
      $('activeHint').textContent = '自动轮转：API 请求按 LRU 在全部允许参与 API 的启用账号间公平分配。';
    }
  },

  renderQuotaCards() {
    const box = $('dashAccounts');
    if (!State.accounts.length) {
      box.innerHTML = `
        <div class="empty-state">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><line x1="19" y1="8" x2="19" y2="14"/><line x1="22" y1="11" x2="16" y2="11"/></svg>
          <h3>还没有 Muse 账号</h3>
          <p>点击右上角「快速登录新增」，或去「导入」登记已有账号</p>
          <div style="display:flex;gap:10px;justify-content:center;margin-top:16px">
            <button class="btn-primary btn-sm" onclick="QuickLogin.open()">⚡ 快速登录新增</button>
            <button class="btn-ghost btn-sm" onclick="goPage('import')">去导入 / 迁移</button>
          </div>
        </div>`;
      return;
    }

    box.innerHTML = '<div class="acc-quota-grid">' + State.accounts.map(a => {
      const q = a.quota || {};
      const inv = a.invite || {};
      const meta = a.session_meta || {};
      const proxyStatus = a.proxy_status || {};
      const isOpen = Boolean(State.openBrowsers && State.openBrowsers[a.id]);
      const pct = q.weekly_used_pct;
      const remainPct = q.weekly_remaining_pct;
      const cls = pct == null ? '' : pct < 50 ? 'ok' : pct < 80 ? 'warn' : 'bad';
      const barCls = pct == null ? '' : pct < 50 ? '' : pct < 80 ? 'warn' : 'bad';
      const plan = (q.plan || meta.plan || '').replace(/\s*plan$/i, '') || '—';
      const isActive = a.id === State.activeId;

      const statusBadge = !a.enabled
        ? '<span class="badge mute">禁用</span>'
        : a.pending ? '<span class="badge info">○ 待登录</span>'
        : a.ok === true ? '<span class="badge ok">● 可用</span>'
        : a.ok === false ? '<span class="badge bad">● 异常</span>'
        : meta.status === 'unavailable' ? '<span class="badge warn">○ 未分配</span>'
        : '<span class="badge warn">○ 未测</span>';

      const weekBalance = remainPct != null
        ? (Number.isInteger(remainPct) ? remainPct : Number(remainPct).toFixed(1)) + '%'
        : (pct != null ? (100 - pct) + '%' : '未查');
      const extraTxt = q.extra_left_text || q.extra_left || '';

      let inviteTxt = '未查';
      if (inv.found) {
        const bits = [];
        if (inv.credit_amount != null) bits.push('$' + inv.credit_amount);
        if (inv.credit_count != null) bits.push(inv.credit_count + ' 积分');
        if (inv.invited_count != null) bits.push('邀 ' + inv.invited_count + ' 人');
        inviteTxt = bits.length ? bits.join(' · ') : '已读';
      } else if (inv.reason) {
        inviteTxt = '—';
      }

      const expTs = a.session_expires_at || a.expires_at;
      const leftSec = (!a.pending && expTs) ? (expTs - Date.now() / 1000) : null;
      const expTxt = a.pending
        ? '未登录'
        : leftSec == null
        ? '未知'
        : leftSec <= 0
          ? '已过期'
          : (leftSec >= 86400 ? `会话剩 ${Math.round(leftSec / 86400)} 天` : `剩 ${Math.max(1, Math.floor(leftSec / 3600))}h`);

      const proxyLabel = a.proxy && a.proxy.server
        ? (proxyStatus.exit_ip ? `代理 ${proxyStatus.exit_ip}` : a.proxy.server.replace(/^https?:\/\/|^socks5h?:\/\//, ''))
        : '默认网络';
      const hasCred = a.has_password || a.has_totp || a.verify_url || a.email;

      return `<div class="acc-quota-card${isActive ? ' is-active' : ''}" style="cursor:default">
        <div class="acc-quota-head">
          <div class="acc-name">
            ${a.color ? `<span class="color-dot" style="background:${esc(a.color)}"></span>` : ''}
            ${isActive ? '<span class="badge ok">API 主号</span>' : ''}
            <span class="mask-sensitive">${esc(a.label)}</span>
          </div>
          <div style="display:flex;align-items:center;gap:6px">
            <span class="acc-plan">${esc(plan)}</span>
            ${statusBadge}
          </div>
        </div>

        ${a.remark ? `<div class="acc-remark mask-sensitive" title="${esc(a.remark)}">${esc(a.remark)}</div>` : ''}

        <div class="acc-quota-row">
          <span>本周余额</span>
          <span class="acc-quota-pct ${cls}">${weekBalance}</span>
        </div>
        <div class="quota-bar">
          <div class="quota-fill ${barCls}" style="width:${Math.min(pct ?? 0, 100)}%"></div>
        </div>
        <div class="acc-quota-foot">
          <span>${pct != null ? '已用 ' + pct + '%' : '未查额度'}</span>
          <span>${q.weekly_reset ? '重置 ' + esc(q.weekly_reset) : expTxt}</span>
        </div>

        <div class="acc-balance-grid">
          <div class="acc-balance-item">
            <div class="acc-balance-label">额外额度</div>
            <div class="acc-balance-value" title="${esc(extraTxt)}">${esc(extraTxt) || '—'}</div>
          </div>
          <div class="acc-balance-item">
            <div class="acc-balance-label">邀请余额</div>
            <div class="acc-balance-value" title="${esc(inv.credit_text || inv.reason || '')}">${esc(inviteTxt)}</div>
          </div>
        </div>

        <div class="acc-card-meta">
          <span class="badge mute" title="${esc(a.note || '')}">${esc(expTxt)}</span>
          ${a.allow_api === false ? '<span class="badge info">🛡 仅手工自用</span>' : ''}
          ${a.cooldown_active ? `<span class="badge bad">🧊 冷却剩 ${a.cooldown_minutes_left}m</span>` : ''}
          ${a.warmup_active ? '<span class="badge warn">🌱 养号期</span>' : ''}
          ${meta.vm_state ? `<span class="badge info">VM:${esc(meta.vm_state)}</span>` : ''}
          <span class="badge ${proxyStatus.proxy_reachable === true ? 'ok' : proxyStatus.proxy_reachable === false ? 'bad' : 'mute'}" title="${esc(proxyStatus.message || '')}">${esc(proxyLabel)}</span>
          ${isOpen ? '<span class="badge ok">Chrome 已打开</span>' : (a.profile_exists ? '<span class="badge mute">独立分身</span>' : '')}
        </div>

        <div class="acc-card-actions">
          ${a.pending
            ? `<button class="btn-primary btn-xs" onclick="Accounts.reloginQuick(${escJsAttr(a.id)})">去登录</button>`
            : `<button class="btn-primary btn-xs" onclick="Accounts.openBrowser(${escJsAttr(a.id)})">${isOpen ? '切到窗口' : '打开独立浏览器'}</button>`}
          ${!a.pending && a.enabled && a.allow_api !== false ? `<button class="btn-ghost btn-xs" onclick="Dashboard.switchAccount(${escJsAttr(isActive ? '' : a.id)})">${isActive ? '取消主号' : '设为API主号'}</button>` : ''}
          ${hasCred ? `<button class="btn-ghost btn-xs" onclick="Accounts.openCredentials(${escJsAttr(a.id)})">凭证</button>` : ''}
          ${!a.pending ? `<button class="btn-ghost btn-xs" onclick="Accounts.quota(${escJsAttr(a.id)})">查额度</button>` : ''}
          <button class="btn-ghost btn-xs" onclick="Accounts.openEnvironment(${escJsAttr(a.id)})">环境</button>
          <button class="btn-ghost btn-xs" onclick="Accounts.openProxy(${escJsAttr(a.id)})">代理</button>
        </div>
      </div>`;
    }).join('') + '</div>';
  },

  updateNavBadge() {
    const badge = $('navAccBadge');
    const n = State.accounts.length;
    badge.hidden = n === 0;
    badge.textContent = n;
  },

  async switchAccount(aid) {
    try {
      const r = await api('/admin/active-account', {
        method: 'POST',
        body: JSON.stringify({ account_id: aid || null }),
      });
      toast(r.mode === 'locked'
        ? `✓ 已锁定「${r.active_label || r.active_account_id}」`
        : '✓ 已恢复自动轮转', 'ok');
      this.load();
    } catch (e) {
      toast('切换失败：' + e.message, 'bad');
    }
  },

  async refreshAll() {
    toast('正在刷新网关状态并同步云端…');
    const ok = await this.load(false, true);
    if (ok) toast('✓ 网关状态已刷新并同步', 'ok');
  },

  async refreshQuota() {
    if (!State.accounts.length) return toast('还没有账号', 'warn');
    toast('正在按需读取全部启用账号额度（约每号 8 秒）…', 'warn');
    try {
      const r = await api('/admin/quota/refresh-all', { method: 'POST' });
      toast(`✓ ${r.message}`, r.fail_count ? 'warn' : 'ok');
    } catch (e) {
      toast('刷新失败：' + e.message, 'bad');
    }
    this.load();
  },

  async refreshInvite() {
    if (!State.accounts.length) return toast('还没有账号', 'warn');
    toast('正在读取全部启用账号邀请余额…', 'warn');
    try {
      const r = await api('/admin/invite/refresh-all', { method: 'POST' });
      toast(`✓ ${r.message}`, r.fail_count ? 'warn' : 'ok');
    } catch (e) {
      toast('读取失败：' + e.message, 'bad');
    }
    this.load();
  },

  async keepaliveAll() {
    toast('正在执行轻量 HTTP 会话保活…');
    try {
      const r = await api('/admin/accounts/keepalive?force=true', { method: 'POST' });
      const n = r.refreshed_count ?? (r.refreshed ? r.refreshed.length : 0);
      toast(`✓ 已轻量检测 ${n} 个账号`, 'ok');
      this.load();
    } catch (e) {
      toast('检测失败：' + e.message, 'bad');
    }
  },

  /* ===== Cookie 生命周期看板与临期自动无头续登 ===== */
  async loadCookieLifecycle() {
    try {
      this.cookieLifecycle = await api('/admin/cookies/lifecycle');
      this.renderCookieLifecycle();
    } catch (e) {
      toast('加载 Cookie 生命周期看板失败：' + e.message, 'bad');
    }
  },

  _fmtDurationLeft(sec) {
    if (sec == null) return '未知';
    if (sec <= 0) {
      const overH = Math.abs(sec) / 3600;
      return overH >= 24 ? `已过期 ${(overH / 24).toFixed(1)} 天` : `已过期 ${Math.max(1, Math.floor(overH))} 小时`;
    }
    const h = sec / 3600;
    if (h >= 24) {
      const d = h / 24;
      return `剩 ${d >= 10 ? Math.round(d) : d.toFixed(1)} 天`;
    }
    if (h >= 1) return `剩 ${h.toFixed(1)} 小时`;
    return `剩 ${Math.max(1, Math.floor(sec / 60))} 分钟`;
  },

  renderCookieLifecycle() {
    const body = $('cookieLifecycleBody');
    const sumEl = $('cookieLifecycleSummary');
    if (!body || !sumEl) return;
    const data = this.cookieLifecycle;
    if (!data) {
      sumEl.textContent = '当前节点暂不支持 Cookie 生命周期看板';
      body.innerHTML = '<tr><td colspan="6" class="empty">暂无数据</td></tr>';
      return;
    }

    const cfg = data.config || {};
    if ($('arEnabled')) $('arEnabled').checked = Boolean(cfg.enabled);
    if ($('arOnAuthErr')) $('arOnAuthErr').checked = cfg.on_auth_error !== false;
    if ($('arLeadHours')) $('arLeadHours').value = cfg.lead_hours ?? 6;
    if ($('arCooldownHours')) $('arCooldownHours').value = cfg.cooldown_hours ?? 4;
    if ($('arMaxFails')) $('arMaxFails').value = cfg.max_consecutive_fails ?? 3;
    if ($('arIntervalSec')) $('arIntervalSec').value = cfg.interval_sec ?? 30;
    if ($('arMaxPerCycle')) $('arMaxPerCycle').value = cfg.max_per_cycle ?? 3;

    const s = data.summary || {};
    const st = data.state || {};
    const lastRes = st.last_result;
    let stateHint = cfg.enabled ? '自动续登守护：已启用（随 15 分钟保活循环触发）' : '自动续登守护：未开启（勾选上方开关并保存即可启用）';
    if (st.running) {
      stateHint = `⏳ 正在执行无头自动续登：${st.current_account || '扫描中…'}`;
    } else if (lastRes && lastRes.checked_at) {
      stateHint += ` · 最近扫描 ${ago(lastRes.checked_at)}（尝试 ${lastRes.attempted || 0}，成功 ${lastRes.succeeded || 0}，失败 ${lastRes.failed || 0}）`;
    }

    sumEl.innerHTML = `
      <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
        <span class="badge bad">🔴 危急/已过期 ${s.critical || 0}</span>
        <span class="badge warn">🟡 24h 内临期 ${s.warn || 0}</span>
        <span class="badge ok">🟢 充足 ${s.ok || 0}</span>
        <span class="badge info">实测 ${s.measured || 0} / 估算 ${s.estimated || 0} / 未知 ${s.unknown || 0}</span>
        <span class="badge mute">支持无人值守续登 ${s.auto_eligible || 0} 号</span>
      </div>
      <div class="text-muted" style="font-size:11.5px;margin-top:6px">${esc(stateHint)}</div>`;

    // compact=1 时复用 State.accounts 构建明细行，避免双份全量账号 JSON 传输
    const nowSec = data.now || Math.floor(Date.now() / 1000);
    const leadSec = Math.max(1, Number(cfg.lead_hours ?? 6)) * 3600;
    const maxFails = Number(cfg.max_consecutive_fails ?? 3);
    const openMap = State.openBrowsers || {};
    const rawItems = Array.isArray(data.items)
      ? data.items
      : (State.accounts || []).map(a => {
          const expAt = a.expires_at;
          const leftSec = expAt ? (Number(expAt) - nowSec) : null;
          const sessAt = a.session_expires_at;
          const sessLeft = sessAt ? (Number(sessAt) - nowSec) : null;
          let tier = 'ok';
          if (a.pending || !a.cookie_count) tier = 'pending';
          else if (a.ok === false || (leftSec != null && leftSec <= leadSec)) tier = 'critical';
          else if (leftSec == null || leftSec <= 24 * 3600) tier = 'warn';
          const ar = a.auto_relogin || {};
          return {
            id: a.id,
            label: a.label || a.email || a.id,
            email: a.email || '',
            enabled: a.enabled !== false,
            pending: Boolean(a.pending),
            ok: a.ok,
            tier,
            expires_at: expAt,
            left_sec: leftSec,
            expiry_source: a.expiry_source || (a.expires_estimated ? 'estimated' : (expAt ? 'measured' : 'unknown')),
            session_expires_at: sessAt,
            session_left_sec: sessLeft,
            last_keepalive: a.last_keepalive,
            is_open: Boolean(openMap[a.id]),
            auto_relogin_eligible: Boolean(a.auto_relogin_eligible),
            auto_relogin_strategy: a.auto_relogin_strategy || 'manual_only',
            auto_relogin: { ...ar, paused: Number(ar.fail_count || 0) >= maxFails },
          };
        }).sort((a, b) => {
          const enDiff = (a.enabled ? 0 : 1) - (b.enabled ? 0 : 1);
          if (enDiff) return enDiff;
          const ord = { critical: 0, warn: 1, ok: 2, pending: 3 };
          const td = (ord[a.tier] ?? 9) - (ord[b.tier] ?? 9);
          if (td) return td;
          return (a.left_sec ?? 9e12) - (b.left_sec ?? 9e12);
        });
    const items = rawItems.filter(r => !r.pending);
    if (!items.length) {
      body.innerHTML = '<tr><td colspan="6" class="empty">暂无已登录账号</td></tr>';
      return;
    }

    const strategyLabels = {
      password_2fa: '密码 + 2FA',
      password: '密码登录',
      verify_url: '接码链接',
      manual_only: '仅手动',
    };

    body.innerHTML = items.map(r => {
      const srcBadge = r.expiry_source === 'measured'
        ? '<span class="badge ok" style="font-size:10.5px">实测</span>'
        : (r.expiry_source === 'estimated'
          ? '<span class="badge warn" style="font-size:10.5px">估算</span>'
          : '<span class="badge mute" style="font-size:10.5px">未知</span>');
      const tierCls = r.tier === 'critical' ? 'bad' : (r.tier === 'warn' ? 'warn' : 'ok');
      const vmlTxt = this._fmtDurationLeft(r.left_sec);
      const sessTxt = r.session_expires_at ? this._fmtDurationLeft(r.session_left_sec) : '—';
      const ar = r.auto_relogin || {};
      const stratTxt = strategyLabels[r.auto_relogin_strategy] || '仅手动';
      let arStatusHtml = '';
      if (!r.auto_relogin_eligible) {
        arStatusHtml = '<span class="badge mute">仅手动</span>';
      } else if (ar.paused) {
        arStatusHtml = `<span class="badge bad" title="${esc(ar.last_error || '')}">已暂停（连败 ${ar.fail_count} 次）</span>`;
      } else if (ar.in_cooldown) {
        arStatusHtml = `<span class="badge warn" title="${esc(ar.last_error || '')}">冷却中 · ${esc(stratTxt)}</span>`;
      } else if (ar.last_ok === true) {
        arStatusHtml = `<span class="badge ok" title="上次续登：${fmtTime(ar.last_success_at)}">${esc(stratTxt)} · 正常</span>`;
      } else {
        arStatusHtml = `<span class="badge info">${esc(stratTxt)}</span>`;
      }

      return `<tr>
        <td>
          <div style="font-weight:600" class="mask-sensitive">${esc(r.label)}</div>
          <div class="text-muted" style="font-size:11px">
            ${!r.enabled ? '<span class="badge mute">已禁用</span> ' : ''}
            ${r.ok === false ? '<span class="badge bad">认证失效</span> ' : ''}
            ${r.is_open ? '<span class="badge ok">窗口打开中</span>' : ''}
          </div>
        </td>
        <td>
          <div style="display:flex;gap:5px;align-items:center;flex-wrap:wrap">
            <span class="badge ${tierCls}" title="${r.expires_at ? fmtTime(r.expires_at) : ''}">${esc(vmlTxt)}</span>
            ${srcBadge}
          </div>
          ${r.expires_at ? `<div class="text-muted mono" style="font-size:10.5px;margin-top:2px">${fmtTime(r.expires_at)}</div>` : ''}
        </td>
        <td class="mono text-muted" style="font-size:11.5px" title="${r.session_expires_at ? fmtTime(r.session_expires_at) : ''}">${esc(sessTxt)}</td>
        <td class="text-muted" style="font-size:11.5px" title="${r.last_keepalive ? fmtTime(r.last_keepalive) : ''}">${ago(r.last_keepalive)}</td>
        <td>
          <div>${arStatusHtml}</div>
          ${ar.last_error ? `<div class="text-muted ellip" style="font-size:10.5px;max-width:210px;color:var(--danger)" title="${esc(ar.last_error)}">${esc(ar.last_error)}</div>` : ''}
        </td>
        <td>
          <div class="acts">
            <button type="button" class="btn-ghost btn-xs" onclick="Dashboard.keepaliveSingle(${escJsAttr(r.id)})">轻量续签</button>
            ${r.auto_relogin_eligible
              ? `<button type="button" class="btn-primary btn-xs" ${r.is_open ? 'disabled title="独立窗口打开中，无法后台无头续登"' : ''} onclick="Dashboard.runAutoRelogin(${escJsAttr(r.id)})">无头续登</button>`
              : `<button type="button" class="btn-ghost btn-xs" onclick="Accounts.reloginQuick(${escJsAttr(r.id)})">手动重登</button>`}
            <button type="button" class="btn-ghost btn-xs" onclick="Accounts.logoutAccount(${escJsAttr(r.id)})" title="一键退出登录转为待登录">退出</button>
          </div>
        </td>
      </tr>`;
    }).join('');
  },

  async saveAutoReloginConfig() {
    const payload = {
      enabled: Boolean($('arEnabled')?.checked),
      on_auth_error: Boolean($('arOnAuthErr')?.checked),
      lead_hours: Number($('arLeadHours')?.value ?? 6),
      cooldown_hours: Number($('arCooldownHours')?.value ?? 4),
      max_consecutive_fails: Number($('arMaxFails')?.value ?? 3),
      interval_sec: Number($('arIntervalSec')?.value ?? 30),
      max_per_cycle: Number($('arMaxPerCycle')?.value ?? 3),
    };
    try {
      await api('/admin/cookies/auto-relogin/config', {
        method: 'PATCH',
        body: JSON.stringify(payload),
      });
      toast('✓ 临期自动无头续登策略已保存', 'ok');
      await this.loadCookieLifecycle();
    } catch (e) {
      toast('保存失败：' + e.message, 'bad');
    }
  },

  async runAutoRelogin(accountId = '') {
    toast(accountId ? '正在为该账号执行无头续登，请稍候…' : '正在扫描临期/失效账号并错峰执行无头续登…');
    try {
      const r = await api('/admin/cookies/auto-relogin/run', {
        method: 'POST',
        body: JSON.stringify(accountId ? { account_id: accountId } : {}),
      });
      if (r.busy) return toast(r.message || '已有自动续登任务运行中', 'warn');
      if (!r.attempted) {
        const skipMsg = (r.skipped && r.skipped[0] && r.skipped[0].reason) || '当前没有需要续登的临期账号';
        toast(skipMsg, 'info');
      } else {
        toast(`✓ 无头续登完成：成功 ${r.succeeded || 0} / 失败 ${r.failed || 0}`, r.failed ? 'warn' : 'ok');
      }
      await this.load(true);
    } catch (e) {
      toast('自动续登执行失败：' + e.message, 'bad');
    }
  },

  async keepaliveSingle(accountId) {
    toast('正在执行单号轻量 HTTP 续签…');
    try {
      const r = await api(`/admin/accounts/${encodeURIComponent(accountId)}/keepalive`, { method: 'POST' });
      toast(r.ok ? '✓ 会话轻量续签有效' : ('续签未通过：' + (r.error || '未知')), r.ok ? 'ok' : 'warn');
      await this.load(true);
    } catch (e) {
      toast('续签失败：' + e.message, 'bad');
    }
  },
};

document.addEventListener('DOMContentLoaded', () => {
  const seg = $('apiSnippetSeg');
  if (seg) {
    seg.onclick = (e) => {
      const btn = e.target.closest('button[data-lang]');
      if (!btn) return;
      Dashboard.snippetLang = btn.dataset.lang;
      $$('button[data-lang]', seg).forEach(b => b.classList.toggle('on', b === btn));
      Dashboard.renderSnippet();
    };
  }
  const pgSeg = $('pgModeSeg');
  if (pgSeg) {
    pgSeg.onclick = (e) => {
      const btn = e.target.closest('button[data-mode]');
      if (!btn) return;
      Dashboard.setPgMode(btn.dataset.mode);
    };
  }
  const chatInput = $('pgChatInput');
  if (chatInput) {
    chatInput.onkeydown = (e) => {
      if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') {
        e.preventDefault();
        Dashboard.sendChat();
      }
    };
  }
});
