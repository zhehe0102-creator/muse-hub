/* ============================================
   Media - 专业媒体资产库（筛选排序、批量 ZIP 打包、专业灯箱与一键再创作）
   ============================================ */

const Media = {
  items: [],
  totalBytes: 0,
  imageCount: 0,
  videoCount: 0,
  filter: 'all',
  sortMode: 'newest',
  searchQuery: '',
  batchMode: false,
  selected: new Set(),

  async load() {
    try {
      const d = await api('/admin/media');
      this.items = d.media || d.files || [];
      this.totalBytes = d.total_bytes || this.items.reduce((s, x) => s + (x.bytes || 0), 0);
      this.imageCount = d.image_count ?? this.items.filter(x => x.kind !== 'video').length;
      this.videoCount = d.video_count ?? this.items.filter(x => x.kind === 'video').length;
      // 清理已不存在的选中项
      const nameSet = new Set(this.items.map(x => x.name));
      for (const n of Array.from(this.selected)) {
        if (!nameSet.has(n)) this.selected.delete(n);
      }
      this.renderStats();
      this.updateFilterCounts();
      this.render();
    } catch (e) {
      if (State.authOK === false) return renderAuthGate();
      $('mediaGrid').innerHTML = `<div class="empty-state" style="grid-column:1/-1"><p>加载失败：${esc(e.message)}</p></div>`;
    }
  },

  renderStats() {
    const box = $('mediaStats');
    if (!box) return;
    box.innerHTML = `
      <div class="stat-card">
        <div class="stat-label">媒体文件总数</div>
        <div class="stat-value">${this.items.length}</div>
        <div class="stat-sub">均已持久化至本地 media 目录</div>
      </div>
      <div class="stat-card ok">
        <div class="stat-label">图片素材</div>
        <div class="stat-value">${this.imageCount}</div>
        <div class="stat-sub">支持一键图生图 / 视频首帧</div>
      </div>
      <div class="stat-card">
        <div class="stat-label">视频素材</div>
        <div class="stat-value">${this.videoCount}</div>
        <div class="stat-sub">内置缩略图与在线播放</div>
      </div>
      <div class="stat-card">
        <div class="stat-label">磁盘总占用</div>
        <div class="stat-value">${esc(fmtBytes(this.totalBytes))}</div>
        <div class="stat-sub">支持批量打包 ZIP 下载或清理</div>
      </div>`;
  },

  updateFilterCounts() {
    const counts = { all: this.items.length, image: this.imageCount, video: this.videoCount };
    Object.entries(counts).forEach(([k, v]) => {
      const el = document.querySelector(`#mediaFilterBar [data-mcnt="${k}"]`);
      if (el) el.textContent = v;
    });
  },

  getFiltered() {
    const q = (this.searchQuery || '').trim().toLowerCase();
    const f = this.filter || 'all';
    const list = this.items.filter(m => {
      const isVid = m.kind === 'video' || /\.(mp4|webm|mov)$/i.test(m.name || '');
      if (f === 'image' && isVid) return false;
      if (f === 'video' && !isVid) return false;
      if (!q) return true;
      const hay = [m.name, m.prompt, m.account_label, m.task_id].join(' ').toLowerCase();
      return hay.includes(q);
    });
    const sm = this.sortMode || 'newest';
    return list.sort((a, b) => {
      if (sm === 'size_desc') return (b.bytes || 0) - (a.bytes || 0);
      if (sm === 'name_asc') return String(a.name || '').localeCompare(String(b.name || ''));
      return (b.mtime || 0) - (a.mtime || 0);
    });
  },

  toggleBatch(force) {
    this.batchMode = typeof force === 'boolean' ? force : !this.batchMode;
    if (!this.batchMode) this.selected.clear();
    this.render();
  },

  toggleSelect(name, checked) {
    if (checked) this.selected.add(name);
    else this.selected.delete(name);
    this.render();
  },

  selectAll(flag) {
    if (flag) this.getFiltered().forEach(m => this.selected.add(m.name));
    else this.selected.clear();
    this.render();
  },

  _renderCardHtml(m, idx) {
    const name = m.name;
    const isVideo = (m.kind === 'video') || /\.(mp4|webm|mov)$/i.test(name);
    const url = '/v1/media/' + encodeURIComponent(name);
    const thumb = m.thumbnail_url || url;
    const isSel = this.selected.has(name);
    const fullUrl = location.origin + url;

    return `<div class="media-card${isSel ? ' is-selected' : ''}" data-media-name="${esc(name)}">
      <div class="media-card-thumb" onclick="${this.batchMode ? `Media.toggleSelect(${escJsAttr(name)}, ${!isSel})` : `Media.previewFiltered(${idx})`}">
        ${this.batchMode ? `<input type="checkbox" class="media-card-check" ${isSel ? 'checked' : ''} onclick="event.stopPropagation()" onchange="Media.toggleSelect(${escJsAttr(name)}, this.checked)">` : ''}
        <img src="${esc(thumb)}" loading="lazy" decoding="async" alt="${esc(name)}" onerror="this.style.opacity='0.25'">
        <span class="media-card-kind">${isVideo ? '🎬 视频' : '🖼 图片'}</span>
      </div>
      <div class="media-card-body">
        <div class="media-card-prompt" title="${esc(m.prompt || name)}">${esc(m.prompt || name)}</div>
        <div class="media-card-meta">
          <span>${esc(fmtBytes(m.bytes || 0))}</span>
          <span title="${fmtTime(m.mtime)}">${ago(m.mtime)}</span>
        </div>
        <div class="media-card-acts">
          <button type="button" class="btn-ghost btn-xs" style="flex:1" onclick="Media.previewFiltered(${idx})">预览</button>
          <button type="button" class="btn-ghost btn-xs" onclick="Accounts.copyText(${escJsAttr(fullUrl)},'媒体直链已复制')" title="复制访问链接">链接</button>
          <a class="btn-ghost btn-xs" href="${url}" download="${esc(name)}" style="text-decoration:none;display:inline-flex;align-items:center" title="下载原文件">下</a>
          <button type="button" class="btn-ghost btn-xs" style="color:var(--danger)" onclick="Media.del(${escJsAttr(name)})" title="删除">删</button>
        </div>
      </div>
    </div>`;
  },

  _teardownObserver() {
    if (this._io) {
      this._io.disconnect();
      this._io = null;
    }
  },

  loadMore() {
    const grid = $('mediaGrid');
    const list = this._filteredCache || [];
    if (!grid || this._renderedCount >= list.length) return;
    const sentinel = $('mediaLoadMoreSentinel');
    if (sentinel) sentinel.remove();

    const pageSize = 40;
    const start = this._renderedCount;
    const end = Math.min(list.length, start + pageSize);
    const html = list.slice(start, end).map((m, offset) => this._renderCardHtml(m, start + offset)).join('');
    grid.insertAdjacentHTML('beforeend', html);
    this._renderedCount = end;

    if (end < list.length) {
      grid.insertAdjacentHTML(
        'beforeend',
        `<div id="mediaLoadMoreSentinel" class="media-load-more"><span>已显示 ${end} / ${list.length} 个媒体</span><button type="button" class="btn-ghost btn-xs" onclick="Media.loadMore()">加载更多</button></div>`
      );
      const nextSentinel = $('mediaLoadMoreSentinel');
      if (nextSentinel && typeof IntersectionObserver !== 'undefined') {
        this._teardownObserver();
        this._io = new IntersectionObserver((entries) => {
          if (entries.some(e => e.isIntersecting)) this.loadMore();
        }, { rootMargin: '240px' });
        this._io.observe(nextSentinel);
      }
    } else {
      this._teardownObserver();
    }
  },

  render() {
    const grid = $('mediaGrid');
    if (!grid) return;
    this._teardownObserver();
    const batchBar = $('mediaBatchBar');
    if (batchBar) batchBar.hidden = !this.batchMode;
    if ($('mediaSelectedCnt')) $('mediaSelectedCnt').textContent = this.selected.size;
    if ($('btnMediaBatch')) $('btnMediaBatch').classList.toggle('btn-primary', this.batchMode);

    const list = this.getFiltered();
    this._filteredCache = list;
    this._renderedCount = 0;
    if (!list.length) {
      grid.innerHTML = `<div class="card" style="grid-column:1/-1">
        <div class="empty-state" style="padding:40px 16px">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5"><rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8.5" cy="8.5" r="1.5"/><polyline points="21 15 16 10 5 21"/></svg>
          <h3>${this.items.length ? '无匹配的媒体文件' : '还没有媒体文件'}</h3>
          <p>${this.items.length ? '试试切换类型或清空搜索词' : '通过 API 网关在线调试台或外部客户端生成的图片和视频都会自动保存在这里'}</p>
          ${!this.items.length ? `<div style="margin-top:14px"><button class="btn-primary btn-sm" onclick="Tasks.jumpToPlayground('image')">去调试台生成一张</button></div>` : ''}
        </div>
      </div>`;
      return;
    }

    grid.innerHTML = '';
    this.loadMore();
  },

  previewFiltered(startIdx) {
    const list = this.getFiltered();
    if (!list.length) return;
    this.openLightbox(list, Math.max(0, Math.min(startIdx, list.length - 1)));
  },

  previewSingle(item) {
    this.openLightbox([item], 0);
  },

  openLightbox(list, startIdx) {
    let idx = startIdx;
    let keyHandler = null;
    let stopVideoRef = null;

    const modal = openModal({
      title: '媒体预览',
      wide: true,
      body: `<div id="lbContent"></div>`,
      footer: `<div id="lbFooter" style="display:flex;gap:8px;flex-wrap:wrap;width:100%;justify-content:flex-end"></div>`,
      onClose() {
        if (stopVideoRef) stopVideoRef();
        if (keyHandler) {
          document.removeEventListener('keydown', keyHandler);
          keyHandler = null;
        }
      },
      onMount(ov, closeFn) {
        const stopVideo = () => {
          const v = ov.querySelector('video');
          if (v) { v.pause(); v.removeAttribute('src'); v.load(); }
        };
        stopVideoRef = stopVideo;
        const cleanupClose = () => {
          closeFn();
        };
        ov.querySelector('[data-close]').onclick = cleanupClose;
        ov.onclick = (e) => { if (e.target === ov) cleanupClose(); };

        const renderSlide = () => {
          stopVideo();
          const m = list[idx];
          if (!m) return cleanupClose();
          const name = m.name;
          const isVideo = (m.kind === 'video') || /\.(mp4|webm|mov)$/i.test(name);
          const url = '/v1/media/' + encodeURIComponent(name);
          const fullUrl = location.origin + url;
          ov.querySelector('.modal-title').textContent = `${name} (${idx + 1}/${list.length})`;

          const bodyBox = ov.querySelector('#lbContent');
          bodyBox.innerHTML = `
            <div class="lightbox-stage">
              ${list.length > 1 ? `<button type="button" class="lightbox-nav prev" id="lbPrev" title="上一张 (←)">‹</button>` : ''}
              ${isVideo
                ? `<video src="${url}" controls autoplay style="width:100%;max-height:60vh"></video>`
                : `<img src="${url}" id="lbImg" class="lb-zoomable" title="点击放大/还原" style="max-width:100%;max-height:60vh;object-fit:contain">`}
              ${list.length > 1 ? `<button type="button" class="lightbox-nav next" id="lbNext" title="下一张 (→)">›</button>` : ''}
            </div>
            <div class="preview-item mt-3">
              <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;font-size:12px">
                <div class="text-muted">
                  ${m.bytes ? `<span>${esc(fmtBytes(m.bytes))}</span> · ` : ''}
                  <span>${fmtTime(m.mtime)}</span>
                  ${m.account_label ? ` · 账号 <span class="mono mask-sensitive">${esc(m.account_label)}</span>` : ''}
                </div>
                <div style="display:flex;gap:6px">
                  ${m.prompt ? `<button type="button" class="btn-ghost btn-xs" id="lbCopyPrompt">复制提示词</button>` : ''}
                  <button type="button" class="btn-ghost btn-xs" id="lbCopyUrl">复制直链</button>
                </div>
              </div>
              ${m.prompt ? `<div style="margin-top:8px;font-size:12.5px;line-height:1.55;white-space:pre-wrap;word-break:break-word">${esc(m.prompt)}</div>` : ''}
            </div>`;

          const foot = ov.querySelector('#lbFooter');
          foot.innerHTML = `
            ${!isVideo ? `<button type="button" class="btn-ghost btn-sm" id="lbReuseImg">🎨 以此图继续修改</button>` : ''}
            ${!isVideo ? `<button type="button" class="btn-ghost btn-sm" id="lbReuseVid">🎬 作视频首帧</button>` : ''}
            ${isVideo ? `<button type="button" class="btn-ghost btn-sm" id="lbEditVid">✏️ 修改此视频</button>` : ''}
            ${isVideo ? `<button type="button" class="btn-ghost btn-sm" id="lbExtendVid">⏭ 尾帧续拍</button>` : ''}
            ${isVideo ? `<button type="button" class="btn-ghost btn-sm" id="lbFrameImg">🖼 抽尾帧去改图</button>` : ''}
            <button type="button" class="btn-ghost btn-sm" id="lbToCanvas">🧩 发送到画布</button>
            <a class="btn-ghost btn-sm" href="${url}" download="${esc(name)}" style="text-decoration:none;display:inline-flex;align-items:center">下载原文件</a>
            <button type="button" class="btn-danger btn-sm" id="lbDel">删除</button>
            <button type="button" class="btn-primary btn-sm" id="lbDone">关闭</button>`;

          const prevBtn = bodyBox.querySelector('#lbPrev');
          const nextBtn = bodyBox.querySelector('#lbNext');
          if (prevBtn) prevBtn.onclick = () => { idx = (idx - 1 + list.length) % list.length; renderSlide(); };
          if (nextBtn) nextBtn.onclick = () => { idx = (idx + 1) % list.length; renderSlide(); };
          const lbImg = bodyBox.querySelector('#lbImg');
          if (lbImg) lbImg.onclick = () => lbImg.classList.toggle('is-zoomed');

          const cp = bodyBox.querySelector('#lbCopyPrompt');
          if (cp) cp.onclick = () => Accounts.copyText(m.prompt, '提示词已复制');
          bodyBox.querySelector('#lbCopyUrl').onclick = () => Accounts.copyText(fullUrl, '媒体直链已复制');

          const ri = foot.querySelector('#lbReuseImg');
          if (ri) ri.onclick = () => { cleanupClose(); Dashboard.openPlaygroundWithRef('image', url, name, { taskId: m.task_id || '', mediaName: name }); };
          const rv = foot.querySelector('#lbReuseVid');
          if (rv) rv.onclick = () => { cleanupClose(); Dashboard.openPlaygroundWithRef('video', url, name, { mediaName: name }); };
          const ev = foot.querySelector('#lbEditVid');
          if (ev) ev.onclick = () => { cleanupClose(); Dashboard.openPlaygroundWithRef('video', url, name, { mediaName: name, isVideo: true, editMode: 'video_edit', taskId: m.task_id || '' }); };
          const xv = foot.querySelector('#lbExtendVid');
          if (xv) xv.onclick = () => { cleanupClose(); Dashboard.openPlaygroundForVideoExtend(name, m.task_id || ''); };
          const fi = foot.querySelector('#lbFrameImg');
          if (fi) fi.onclick = () => { cleanupClose(); Dashboard.extractVideoFrameToPlayground(name, 'image', { sourceVideo: name }); };
          const tc = foot.querySelector('#lbToCanvas');
          if (tc) tc.onclick = () => { cleanupClose(); if (typeof Canvas !== 'undefined') Canvas.openWithMedia(name, isVideo, m.prompt || name, m.task_id || ''); };

          foot.querySelector('#lbDone').onclick = cleanupClose;
          foot.querySelector('#lbDel').onclick = async () => {
            if (!await confirmDialog(`确定永久删除「${name}」？`, { danger: true, title: '删除媒体' })) return;
            try {
              await api('/admin/media/' + encodeURIComponent(name), { method: 'DELETE' });
              toast('已删除', 'ok');
              list.splice(idx, 1);
              Media.load();
              if (!list.length) cleanupClose();
              else { idx = Math.min(idx, list.length - 1); renderSlide(); }
            } catch (e) {
              toast('删除失败：' + e.message, 'bad');
            }
          };
        };

        keyHandler = (e) => {
          if (!document.body.contains(ov)) return;
          const overlays = document.querySelectorAll('.modal-overlay');
          if (overlays.length && overlays[overlays.length - 1] !== ov) return;
          if (e.key === 'ArrowLeft' && list.length > 1) {
            idx = (idx - 1 + list.length) % list.length;
            renderSlide();
          } else if (e.key === 'ArrowRight' && list.length > 1) {
            idx = (idx + 1) % list.length;
            renderSlide();
          } else if (e.key === 'Escape') {
            cleanupClose();
          }
        };
        document.addEventListener('keydown', keyHandler);
        renderSlide();
      },
    });
    return modal;
  },

  async downloadSelectedZip() {
    const names = Array.from(this.selected);
    if (!names.length) return toast('请先勾选要打包下载的文件', 'warn');
    toast(`正在打包 ${names.length} 个文件…`);
    try {
      const headers = { 'Content-Type': 'application/json' };
      if (State.key) headers['Authorization'] = 'Bearer ' + State.key;
      const resp = await fetch('/admin/media/download-zip', {
        method: 'POST',
        headers,
        body: JSON.stringify({ names }),
      });
      if (!resp.ok) throw new Error('打包失败 (HTTP ' + resp.status + ')');
      const blob = await resp.blob();
      downloadBlob(blob, `muse-media-${new Date().toISOString().slice(0, 10)}.zip`);
      toast(`✓ 已开始下载 ${names.length} 个文件的 ZIP 包`, 'ok');
    } catch (e) {
      toast('打包失败：' + e.message, 'bad');
    }
  },

  async deleteSelected() {
    const names = Array.from(this.selected);
    if (!names.length) return toast('请先勾选要删除的文件', 'warn');
    if (!await confirmDialog(`确定永久删除选中的 ${names.length} 个媒体文件？此操作不可撤销。`, { danger: true, title: '批量删除媒体' })) return;
    try {
      const r = await api('/admin/media/delete', {
        method: 'POST',
        body: JSON.stringify({ names }),
      });
      this.selected.clear();
      this.batchMode = false;
      toast(`✓ 已删除 ${r.removed ?? 0} 个媒体文件`, 'ok');
      this.load();
    } catch (e) {
      toast('删除失败：' + e.message, 'bad');
    }
  },

  async del(name) {
    if (!await confirmDialog(`确定删除「${name}」？`, { danger: true, title: '删除媒体' })) return;
    try {
      await api('/admin/media/' + encodeURIComponent(name), { method: 'DELETE' });
      this.selected.delete(name);
      toast('已删除', 'ok');
      this.load();
    } catch (e) {
      toast('失败：' + e.message, 'bad');
    }
  },
};

document.addEventListener('DOMContentLoaded', () => {
  const MEDIA_PREFS_KEY = 'muse_media_prefs_v1';
  const loadMediaPrefs = () => {
    try { return JSON.parse(localStorage.getItem(MEDIA_PREFS_KEY) || '{}') || {}; } catch (_) { return {}; }
  };
  const saveMediaPrefs = () => {
    try { localStorage.setItem(MEDIA_PREFS_KEY, JSON.stringify({ filter: Media.filter, sortMode: Media.sortMode })); } catch (_) {}
  };
  const saved = loadMediaPrefs();
  if (saved.filter && ['all', 'image', 'video'].includes(saved.filter)) {
    Media.filter = saved.filter;
  }
  if (saved.sortMode) {
    Media.sortMode = saved.sortMode;
  }

  const fbar = $('mediaFilterBar');
  if (fbar) {
    $$('button[data-mf]', fbar).forEach(b => b.classList.toggle('on', b.dataset.mf === Media.filter));
    fbar.onclick = (e) => {
      const btn = e.target.closest('button[data-mf]');
      if (!btn) return;
      Media.filter = btn.dataset.mf;
      $$('button[data-mf]', fbar).forEach(b => b.classList.toggle('on', b === btn));
      saveMediaPrefs();
      Media.render();
    };
  }
  const search = $('mediaSearch');
  if (search) {
    const onSearch = debounce(() => {
      Media.searchQuery = search.value;
      Media.render();
    }, 120);
    search.oninput = onSearch;
  }
  const sortSel = $('mediaSort');
  if (sortSel) {
    if (Media.sortMode) sortSel.value = Media.sortMode;
    sortSel.onchange = () => {
      Media.sortMode = sortSel.value;
      saveMediaPrefs();
      Media.render();
    };
  }
});
