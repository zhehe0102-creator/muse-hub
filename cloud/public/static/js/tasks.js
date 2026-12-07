/* ============================================
   Tasks - API 生成任务队列（自动轮询、筛选搜索、详情、重试与安全清理）
   ============================================ */

const Tasks = {
  items: [],
  counts: { total: 0, active: 0, completed: 0, failed: 0, image: 0, video: 0 },
  filter: 'all',
  searchQuery: '',
  pollTimer: null,

  stopPolling() {
    if (this.pollTimer) {
      clearInterval(this.pollTimer);
      this.pollTimer = null;
    }
    const pill = $('taskAutoPollPill');
    if (pill) pill.hidden = true;
  },

  ensurePolling() {
    const hasActive = (this.counts && this.counts.active > 0);
    const pill = $('taskAutoPollPill');
    if (pill) pill.hidden = !hasActive;
    if (!hasActive || State.page !== 'tasks') {
      this.stopPolling();
      return;
    }
    if (this.pollTimer) return;
    this.pollTimer = setInterval(() => {
      if (document.hidden) return;
      if (State.page !== 'tasks') {
        this.stopPolling();
        return;
      }
      this.load(true);
    }, 3000);
  },

  jumpToPlayground(mode) {
    goPage('dashboard');
    history.replaceState({}, '', '#dashboard');
    if (typeof Dashboard !== 'undefined') {
      Dashboard.setPgMode(mode);
      const card = $('apiPlaygroundCard');
      if (card) setTimeout(() => card.scrollIntoView({ behavior: 'smooth', block: 'start' }), 80);
    }
  },

  async load(silent = false) {
    try {
      const d = await api('/admin/tasks?limit=150');
      this.items = d.tasks || [];
      this.counts = d.counts || {
        total: this.items.length,
        active: this.items.filter(t => t.status === 'queued' || t.status === 'processing').length,
        completed: this.items.filter(t => t.status === 'completed').length,
        failed: this.items.filter(t => t.status === 'failed' || t.status === 'interrupted').length,
        image: this.items.filter(t => t.kind === 'image').length,
        video: this.items.filter(t => t.kind === 'video').length,
      };
      this.renderStats();
      this.updateFilterCounts();
      this.render();
      this.ensurePolling();
    } catch (e) {
      if (State.authOK === false) return renderAuthGate();
      if (!silent) {
        $('taskBody').innerHTML = `<tr><td colspan="8" class="empty">加载失败：${esc(e.message)}</td></tr>`;
      }
    }
  },

  renderStats() {
    const box = $('taskStats');
    if (!box) return;
    const c = this.counts;
    box.innerHTML = `
      <div class="stat-card">
        <div class="stat-label">任务总数</div>
        <div class="stat-value">${c.total ?? 0}</div>
        <div class="stat-sub">图片 ${c.image ?? 0} · 视频 ${c.video ?? 0}</div>
      </div>
      <div class="stat-card ${c.active ? 'warn' : ''}">
        <div class="stat-label">排队 / 进行中</div>
        <div class="stat-value">${c.active ?? 0}</div>
        <div class="stat-sub">${c.active ? '每 3 秒自动刷新进度' : '当前队列空闲'}</div>
      </div>
      <div class="stat-card ok">
        <div class="stat-label">已完成</div>
        <div class="stat-value">${c.completed ?? 0}</div>
        <div class="stat-sub">结果已自动入媒体库</div>
      </div>
      <div class="stat-card ${c.failed ? 'bad' : ''}">
        <div class="stat-label">失败 / 中断</div>
        <div class="stat-value">${c.failed ?? 0}</div>
        <div class="stat-sub">支持单条一键重试</div>
      </div>`;
  },

  updateFilterCounts() {
    const c = this.counts || {};
    Object.entries(c).forEach(([k, v]) => {
      const el = document.querySelector(`#taskFilterBar [data-tcnt="${k}"]`);
      if (el) el.textContent = v;
    });
  },

  getFiltered() {
    const q = (this.searchQuery || '').trim().toLowerCase();
    const f = this.filter || 'all';
    return this.items.filter(t => {
      if (f === 'active' && t.status !== 'queued' && t.status !== 'processing') return false;
      if (f === 'completed' && t.status !== 'completed') return false;
      if (f === 'failed' && t.status !== 'failed' && t.status !== 'interrupted') return false;
      if (f === 'image' && t.kind !== 'image') return false;
      if (f === 'video' && t.kind !== 'video') return false;
      if (!q) return true;
      const hay = [t.id, t.prompt, t.error, t.account, t.account_label, t.kind, t.status].join(' ').toLowerCase();
      return hay.includes(q);
    });
  },

  render() {
    const body = $('taskBody');
    if (!body) return;
    const list = this.getFiltered();
    if (!list.length) {
      body.innerHTML = `<tr><td colspan="8" class="empty">
        ${this.items.length ? '当前筛选条件下没有匹配的任务' : '还没有生成任务，点击右上角「+ 生图任务」或通过 API 发起请求即可查看'}
      </td></tr>`;
      return;
    }

    const statusMap = {
      queued: ['排队中', 'mute'],
      processing: ['进行中', 'info'],
      completed: ['已完成', 'ok'],
      failed: ['失败', 'bad'],
      interrupted: ['已中断', 'warn'],
    };

    body.innerHTML = list.map(t => {
      const [txt, cls] = statusMap[t.status] || [t.status, 'mute'];
      const pct = t.progress ?? (t.status === 'completed' ? 100 : 0);
      const isVideo = t.kind === 'video';
      const timing = [
        t.queue_elapsed != null && t.queue_elapsed > 0 ? `排队 ${Number(t.queue_elapsed).toFixed(1)}s` : '',
        t.elapsed != null ? `生成 ${Number(t.elapsed).toFixed(1)}s` : '',
      ].filter(Boolean).join(' · ');

      const thumbHtml = t.thumbnail_url
        ? `<img class="task-thumb" src="${esc(t.thumbnail_url)}" loading="lazy" alt="预览" onclick="Tasks.previewMedia(${escJsAttr(t.id)})" title="点击高清预览">`
        : `<div class="task-thumb-placeholder" title="暂无预览">${isVideo ? '🎬' : '🎨'}</div>`;

      const localMediaUrl = t.filename ? ('/v1/media/' + encodeURIComponent(t.filename)) : (t.url || '');

      return `<tr>
        <td>${thumbHtml}</td>
        <td><span class="badge ${isVideo ? 'warn' : 'info'}">${isVideo ? '视频' : '图片'}</span></td>
        <td style="max-width:340px">
          <div class="ellip" style="font-weight:600;cursor:pointer" title="点击查看详情：${esc(t.prompt)}" onclick="Tasks.openDetail(${escJsAttr(t.id)})">${esc(t.prompt || '(无提示词)')}</div>
          ${t.error ? `<div class="ellip" style="font-size:11px;color:var(--danger);margin-top:2px" title="${esc(t.error)}">${esc(t.error)}</div>` : ''}
        </td>
        <td><span class="badge ${cls}">${esc(txt)}</span></td>
        <td>
          <div class="task-progress"><div class="task-progress-fill" style="width:${pct}%"></div></div>
          <div class="text-muted mono" style="font-size:10.5px;margin-top:3px">${pct}%${timing ? ' · ' + esc(timing) : ''}</div>
        </td>
        <td class="mono text-muted mask-sensitive" style="font-size:11.5px;max-width:160px" title="${esc(t.account_label || t.account || '')}">
          <div class="ellip">${esc(t.account_label || t.account || '—')}</div>
        </td>
        <td class="text-muted" style="font-size:11.5px;white-space:nowrap" title="${fmtTime(t.created_at)}">${ago(t.created_at)}</td>
        <td>
          <div class="acts">
            <button type="button" class="btn-ghost btn-xs" onclick="Tasks.openDetail(${escJsAttr(t.id)})">详情</button>
            ${t.filename && t.status === 'completed' ? `<button type="button" class="btn-ghost btn-xs" onclick="Tasks.sendToCanvas(${escJsAttr(t.id)})" title="发送到无限画布继续二创/续拍">🧩 画布</button>` : ''}
            ${t.status === 'failed' ? `<button type="button" class="btn-ghost btn-xs" onclick="Tasks.fixWithDirector(${escJsAttr(t.id)})" title="带入画布 AI 导演工坊诊断纠错并重写提示词">🎬 纠错</button>` : ''}
            <button type="button" class="btn-ghost btn-xs" onclick="Tasks.retry(${escJsAttr(t.id)})" title="按原提示词重新生成">重试</button>
            ${localMediaUrl && t.status === 'completed' ? `<a class="btn-ghost btn-xs" href="${esc(localMediaUrl)}" download="${esc(t.filename || 'muse-output')}" style="text-decoration:none;display:inline-flex;align-items:center">下载</a>` : ''}
            <button type="button" class="btn-ghost btn-xs" style="color:var(--danger)" onclick="Tasks.del(${escJsAttr(t.id)})" title="删除该记录">删</button>
          </div>
        </td>
      </tr>`;
    }).join('');
  },

  previewMedia(tid) {
    const t = this.items.find(x => x.id === tid);
    if (!t || !t.filename) return this.openDetail(tid);
    if (typeof Media !== 'undefined') {
      Media.previewSingle({
        name: t.filename,
        kind: t.kind,
        prompt: t.prompt,
        account_label: t.account_label,
        mtime: t.updated_at || t.created_at,
        bytes: (t.result && (t.result.size || t.result.bytes)) || 0,
      });
    }
  },

  openDetail(tid) {
    const t = this.items.find(x => x.id === tid);
    if (!t) return;
    const isVideo = t.kind === 'video';
    const localUrl = t.filename ? ('/v1/media/' + encodeURIComponent(t.filename)) : (t.url || '');
    openModal({
      title: `任务详情：${t.id}`,
      wide: true,
      body: `
        <div class="preview-list" style="gap:10px;margin-top:0">
          <div class="preview-item">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:6px">
              <span class="text-muted" style="font-size:11.5px">提示词 (Prompt)</span>
              <button type="button" class="btn-ghost btn-xs" onclick="Accounts.copyText(${escJsAttr(t.prompt || '')},'提示词已复制')">复制提示词</button>
            </div>
            <div style="font-size:13px;line-height:1.6;white-space:pre-wrap;word-break:break-word">${esc(t.prompt || '—')}</div>
          </div>
          <div class="env-spec-grid">
            <div class="env-spec-item"><div class="env-spec-label">类型 / 状态</div><div class="env-spec-val">${isVideo ? '视频' : '图片'} · ${esc(t.status)} (${t.progress ?? 0}%)</div></div>
            <div class="env-spec-item"><div class="env-spec-label">执行账号</div><div class="env-spec-val mask-sensitive">${esc(t.account_label || t.account || '—')}</div></div>
            <div class="env-spec-item"><div class="env-spec-label">创建时间</div><div class="env-spec-val">${fmtTime(t.created_at)}</div></div>
            <div class="env-spec-item"><div class="env-spec-label">排队 / 生成耗时</div><div class="env-spec-val">${t.queue_elapsed != null ? Number(t.queue_elapsed).toFixed(1) + 's' : '0s'} / ${t.elapsed != null ? Number(t.elapsed).toFixed(1) + 's' : '—'}</div></div>
          </div>
          ${t.error ? `<div class="hint" style="margin:0;color:var(--danger);border-color:rgba(239,68,68,.35)"><b>错误信息：</b>${esc(t.error)}</div>` : ''}
          ${localUrl && t.status === 'completed' ? `
            <div class="pg-result">
              ${isVideo
                ? `<video src="${esc(localUrl)}" controls style="width:100%;max-height:46vh"></video>`
                : `<img src="${esc(localUrl)}" style="max-height:46vh;margin:0 auto" alt="">`}
            </div>` : ''}
        </div>`,
      footer: `
        ${t.filename && t.status === 'completed' ? `<button type="button" class="btn-ghost" data-tocanvas>🧩 发送到画布</button>` : ''}
        ${t.status === 'failed' ? `<button type="button" class="btn-ghost" data-director-fix>🎬 交给 AI 导演纠错</button>` : ''}
        <button type="button" class="btn-ghost" data-retry>重新生成</button>
        ${localUrl && t.status === 'completed' ? `<a class="btn-ghost" href="${esc(localUrl)}" download="${esc(t.filename || 'muse-output')}" style="text-decoration:none;display:inline-flex;align-items:center">下载结果</a>` : ''}
        <button type="button" class="btn-primary" data-close>关闭</button>`,
      onMount(ov, closeFn) {
        ov.querySelector('[data-close]').onclick = closeFn;
        ov.querySelector('[data-retry]').onclick = () => { closeFn(); Tasks.retry(tid); };
        const tc = ov.querySelector('[data-tocanvas]');
        if (tc) tc.onclick = () => { closeFn(); Tasks.sendToCanvas(tid); };
        const df = ov.querySelector('[data-director-fix]');
        if (df) df.onclick = () => { closeFn(); Tasks.fixWithDirector(tid); };
      },
    });
  },

  sendToCanvas(tid) {
    const t = this.items.find(x => x.id === tid);
    if (!t || !t.filename) return toast('该任务暂无可发送的媒体文件', 'warn');
    if (typeof Canvas !== 'undefined' && Canvas.openWithMedia) {
      Canvas.openWithMedia(t.filename, t.kind === 'video', t.prompt || t.filename, t.id);
    }
  },

  async fixWithDirector(tid) {
    const t = this.items.find(x => x.id === tid);
    if (!t) return;
    goPage('canvas');
    history.replaceState({}, '', '#canvas');
    if (typeof PromptStudio !== 'undefined' && PromptStudio.open) {
      await PromptStudio.open();
      const ask = `这条${t.kind === 'video' ? '视频' : '图片'}任务生成失败了，请帮我诊断冲突或短板并重写成可直接稳定出片的提示词卡片：\n\n【失败原因】：${t.error || '未知错误'}\n【原提示词】：${t.prompt || '(无)'}`;
      PromptStudio.sendQuick(ask);
    }
  },

  async retry(tid) {
    try {
      const r = await api(`/admin/tasks/${encodeURIComponent(tid)}/retry`, { method: 'POST' });
      toast(`✓ 已重新入队 (${r.task_id || r.id || '新任务'})`, 'ok');
      this.load();
    } catch (e) {
      toast('重试失败：' + e.message, 'bad');
    }
  },

  async del(tid) {
    try {
      await api(`/admin/tasks/${encodeURIComponent(tid)}`, { method: 'DELETE' });
      toast('已删除任务记录', 'ok');
      this.load();
    } catch (e) {
      toast('删除失败：' + e.message, 'bad');
    }
  },

  async clear(scope = 'finished') {
    const label = scope === 'failed' ? '全部失败/中断的任务记录' : '全部已结束的任务记录（保留排队和进行中的任务）';
    if (!await confirmDialog(`确定清理${label}？`, { title: '清理任务记录' })) return;
    try {
      const r = await api('/admin/tasks/clear', {
        method: 'POST',
        body: JSON.stringify({ scope }),
      });
      toast(`✓ 已清理 ${r.removed ?? 0} 条任务记录`, 'ok');
      this.load();
    } catch (e) {
      toast('清理失败：' + e.message, 'bad');
    }
  },
};

document.addEventListener('DOMContentLoaded', () => {
  const fbar = $('taskFilterBar');
  if (fbar) {
    fbar.onclick = (e) => {
      const btn = e.target.closest('button[data-tf]');
      if (!btn) return;
      Tasks.filter = btn.dataset.tf;
      $$('button[data-tf]', fbar).forEach(b => b.classList.toggle('on', b === btn));
      Tasks.render();
    };
  }
  const search = $('taskSearch');
  if (search) {
    const onSearch = debounce(() => {
      Tasks.searchQuery = search.value;
      Tasks.render();
    }, 120);
    search.oninput = onSearch;
  }
});
