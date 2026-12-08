/* ============================================
   Accounts - Muse 账号库（卡片/列表双视图、实时2FA、一键收码、搜索与批量）
   ============================================ */

const LOGIN_TYPE_LABELS = {
  email_otp: '接码链接',
  password_2fa: '密码+2FA',
  password_otp: '密码+接码',
  password: '密码登录',
  cookie: 'Cookie',
};

const VIEW_MODE_STORE = 'muse_hub_acc_view';
const SORT_MODE_STORE = 'muse_hub_acc_sort';
const PRIVACY_MASK_STORE = 'muse_hub_privacy_mask';

const Accounts = {
  viewMode: localStorage.getItem(VIEW_MODE_STORE) || 'card',
  sortMode: localStorage.getItem(SORT_MODE_STORE) || 'starred',
  privacyMasked: localStorage.getItem(PRIVACY_MASK_STORE) === '1',
  searchQuery: '',
  tagFilter: '',
  batchMode: false,
  selectedIds: new Set(),
  lastSelectedId: null,
  _searchIndex: new Map(),
  quotaLoadingIds: new Set(),
  clipClearTimer: null,
  totpMap: {},
  totpTimer: null,
  totpFetching: false,
  credCache: {},
  otpResultMap: {},
  qaPreviewData: null,
  qaTimer: null,

  applyPrivacyMask() {
    document.body.classList.toggle('privacy-masked', Boolean(this.privacyMasked));
    const btn = $('btnPrivacyMask');
    if (btn) {
      btn.classList.toggle('btn-primary', Boolean(this.privacyMasked));
      btn.classList.toggle('btn-ghost', !this.privacyMasked);
      btn.textContent = this.privacyMasked ? '🙈 已遮罩' : '👁 隐私遮罩';
    }
  },

  togglePrivacyMask(force) {
    this.privacyMasked = typeof force === 'boolean' ? force : !this.privacyMasked;
    localStorage.setItem(PRIVACY_MASK_STORE, this.privacyMasked ? '1' : '0');
    this.applyPrivacyMask();
    toast(this.privacyMasked ? '已开启隐私遮罩（悬停可临时查看）' : '已关闭隐私遮罩', 'ok');
  },

  async toggleStar(id) {
    const acc = State.accounts.find(a => a.id === id);
    if (!acc) return;
    const prev = Boolean(acc.starred);
    const next = !prev;
    // 乐观更新：先即时切换界面，失败再回滚
    acc.starred = next;
    if (this.sortMode === 'starred') this.render();
    else this.patchAccountNode(id);
    this.updateFilterCounts();
    try {
      await api(`/admin/accounts/${id}`, {
        method: 'PATCH',
        body: JSON.stringify({ starred: next }),
      });
      toast(next ? '★ 已置顶收藏' : '已取消收藏', 'ok');
    } catch (e) {
      acc.starred = prev;
      if (this.sortMode === 'starred') this.render();
      else this.patchAccountNode(id);
      this.updateFilterCounts();
      toast('操作失败：' + e.message, 'bad');
    }
  },

  quickEditRemark(id) {
    const acc = State.accounts.find(a => a.id === id);
    if (!acc) return;
    openModal({
      title: `快捷备注：${acc.email || acc.label}`,
      body: `
        <div class="form-row">
          <div class="form-group" style="flex:2">
            <label>备注说明</label>
            <input type="text" id="qrRemark" value="${esc(acc.remark || '')}" placeholder="例如：主力号 / 本周已用完">
          </div>
          <div class="form-group" style="flex:1">
            <label>建议节点</label>
            <input type="text" id="qrRegion" value="${esc(acc.region_hint || '')}" placeholder="JP / US">
          </div>
        </div>
        <div class="form-group mt-2">
          <label>分组标签（多个用逗号分隔，如：主力Pro, 日本组, API池）</label>
          <input type="text" id="qrTags" value="${esc((acc.tags || []).join(', '))}" placeholder="主力, 日本组">
        </div>`,
      footer: '<button class="btn-ghost" data-cancel>取消</button><button class="btn-primary" data-ok>保存</button>',
      onMount(ov, closeFn) {
        const inp = ov.querySelector('#qrRemark');
        const save = async () => {
          try {
            const rawTags = (ov.querySelector('#qrTags')?.value || '').trim();
            const tags = rawTags ? rawTags.replace(/，/g, ',').split(',').map(s => s.trim()).filter(Boolean) : [];
            await api(`/admin/accounts/${id}`, {
              method: 'PATCH',
              body: JSON.stringify({
                remark: inp.value.trim(),
                region_hint: ov.querySelector('#qrRegion').value.trim(),
                tags,
              }),
            });
            toast('✓ 备注与标签已更新', 'ok');
            closeFn();
            Accounts.load();
          } catch (e) {
            toast('保存失败：' + e.message, 'bad');
          }
        };
        ov.querySelector('[data-cancel]').onclick = closeFn;
        ov.querySelector('[data-ok]').onclick = save;
        inp.onkeydown = (e) => { if (e.key === 'Enter') save(); };
        setTimeout(() => { inp.focus(); inp.select(); }, 80);
      },
    });
  },

  async pasteFromClipboard() {
    try {
      const txt = await navigator.clipboard.readText();
      if (!txt || !txt.trim()) return toast('剪贴板为空', 'warn');
      const inp = $('quickAddInput');
      if (inp) {
        inp.value = txt.trim();
        inp.focus();
      }
      await this.runQuickAddPreview();
    } catch (e) {
      toast('浏览器未授权自动读剪贴板，请在输入框内直接按 Cmd/Ctrl + V 粘贴', 'warn');
      if ($('quickAddInput')) $('quickAddInput').focus();
    }
  },

  async runQuickAddPreview() {
    const inp = $('quickAddInput');
    const prevEl = $('quickAddPreview');
    const btn = $('quickAddSubmitBtn');
    if (!inp || !prevEl || !btn) return;
    const content = inp.value.trim();
    if (!content) {
      this.qaPreviewData = null;
      prevEl.hidden = true;
      prevEl.innerHTML = '';
      btn.disabled = true;
      btn.textContent = '立即入库';
      return;
    }
    try {
      const d = await api('/admin/accounts/cards/preview', {
        method: 'POST',
        body: JSON.stringify({ content }),
      });
      this.qaPreviewData = d;
      prevEl.hidden = false;
      if (d.count > 0) {
        const newCnt = d.entries.filter(x => !x.exists).length;
        const dupCnt = d.count - newCnt;
        const chips = d.entries.slice(0, 8).map(it =>
          `<span class="qa-chip">${esc(it.email || it.label)} <span class="badge ${it.exists ? 'warn' : 'info'}" style="padding:1px 5px;font-size:10px">${it.exists ? '已存在' : esc(it.login_type_label)}</span></span>`
        ).join('') + (d.count > 8 ? `<span class="qa-chip">… 共 ${d.count} 个</span>` : '');
        prevEl.innerHTML = `
          <div class="flex items-center justify-between gap-2" style="flex-wrap:wrap;font-size:12px">
            <span>已识别 <b>${d.count}</b> 个账号（新增 <b>${newCnt}</b>${dupCnt ? ` · 已有 ${dupCnt}` : ''}）· ${esc(d.format_hint)}</span>
            <button type="button" class="btn-ghost btn-xs" onclick="Accounts.clearQuickAdd()">清空</button>
          </div>
          <div class="qa-chips">${chips}</div>`;
        btn.disabled = false;
        btn.textContent = `立即入库 (${newCnt || d.count})`;
      } else {
        prevEl.innerHTML = `<div class="flex items-center justify-between gap-2" style="font-size:12px;color:var(--danger)">
          <span>未识别出邮箱、密码或接码链接，请检查粘贴格式</span>
          <button type="button" class="btn-ghost btn-xs" onclick="Accounts.clearQuickAdd()">清空</button>
        </div>`;
        btn.disabled = true;
        btn.textContent = '立即入库';
      }
    } catch (e) {
      this.qaPreviewData = null;
      prevEl.hidden = false;
      prevEl.innerHTML = `<div style="font-size:12px;color:var(--danger)">解析出错：${esc(e.message)}</div>`;
      btn.disabled = true;
    }
  },

  clearQuickAdd() {
    if ($('quickAddInput')) $('quickAddInput').value = '';
    this.qaPreviewData = null;
    if ($('quickAddPreview')) { $('quickAddPreview').hidden = true; $('quickAddPreview').innerHTML = ''; }
    if ($('quickAddSubmitBtn')) { $('quickAddSubmitBtn').disabled = true; $('quickAddSubmitBtn').textContent = '立即入库'; }
  },

  async quickAddSubmit() {
    const inp = $('quickAddInput');
    const btn = $('quickAddSubmitBtn');
    if (!inp || !inp.value.trim()) return;
    if (btn) { btn.disabled = true; btn.textContent = '入库中…'; }
    try {
      const r = await api('/admin/accounts/cards/import', {
        method: 'POST',
        body: JSON.stringify({ content: inp.value.trim(), skip_existing: true }),
      });
      this.clearQuickAdd();
      const parts = [`新增 ${r.count} 个`];
      if (r.skipped_count) parts.push(`跳过重复 ${r.skipped_count} 个`);
      toast(`✓ 免登录建档成功：${parts.join('，')}`, 'ok');
      await this.load();
    } catch (e) {
      toast('入库失败：' + e.message, 'bad');
      if (btn) { btn.disabled = false; btn.textContent = '立即入库'; }
    }
  },

  async copyText(txt, tip = '已复制到剪贴板', sensitive = false) {
    if (!txt) return toast('没有可复制的内容', 'warn');
    try {
      await navigator.clipboard.writeText(txt);
      toast('✓ ' + tip + (sensitive ? '（30s后自动清剪贴板）' : ''), 'ok');
    } catch (e) {
      const ta = document.createElement('textarea');
      ta.value = txt;
      document.body.appendChild(ta);
      ta.select();
      document.execCommand('copy');
      ta.remove();
      toast('✓ ' + tip, 'ok');
    }
    if (sensitive && navigator.clipboard && navigator.clipboard.writeText) {
      clearTimeout(this.clipClearTimer);
      this.clipClearTimer = setTimeout(async () => {
        try {
          const cur = await navigator.clipboard.readText();
          if (cur === txt) await navigator.clipboard.writeText('');
        } catch (e) {}
      }, 30000);
    }
  },

  async copyPassword(id) {
    try {
      let cred = this.credCache[id];
      if (!cred) {
        cred = await api(`/admin/accounts/${id}/credentials`);
        this.credCache[id] = cred;
      }
      if (!cred.password) return toast('该账号未保存密码', 'warn');
      await this.copyText(cred.password, '密码已复制', true);
    } catch (e) {
      toast('读取密码失败：' + e.message, 'bad');
    }
  },

  async copyLiveTotp(id) {
    const t = this.totpMap[id];
    if (t && t.code && t.remaining > 1) {
      return this.copyText(t.code, `2FA 码 ${t.code} 已复制（剩 ${t.remaining}s）`, true);
    }
    try {
      const fresh = await api(`/admin/accounts/${id}/totp`);
      this.totpMap[id] = fresh;
      this.render();
      this.ensureTotpTicker();
      await this.copyText(fresh.code, `2FA 码 ${fresh.code} 已复制（剩 ${fresh.remaining}s）`, true);
    } catch (e) {
      toast('获取 2FA 码失败：' + e.message, 'bad');
    }
  },

  async fetchOtp(id) {
    const acc = State.accounts.find(a => a.id === id);
    if (!acc || !acc.verify_url) return toast('该账号未配置接码链接', 'warn');
    this.otpResultMap[id] = { loading: true };
    this.render();
    try {
      const r = await api(`/admin/accounts/${id}/fetch-otp`, { method: 'POST' });
      this.otpResultMap[id] = r;
      this.render();
      if (r.primary_code) {
        toast(`✓ 已提取验证码：${r.primary_code}`, 'ok');
      } else {
        toast('已拉取接码内容，未自动匹配到 6 位数字，请查看摘要', 'warn');
      }
    } catch (e) {
      this.otpResultMap[id] = { error: e.message };
      this.render();
      toast('拉取失败：' + e.message, 'bad');
    }
  },

  clearOtpResult(id) {
    delete this.otpResultMap[id];
    this.render();
  },

  async load(silent = false, forceSync = false) {
    try {
      const d = await api(forceSync ? '/admin/status?sync=1' : '/admin/status');
      State.lastStatusRefreshAt = Date.now();
      State.accounts = d.accounts || [];
      this.rebuildSearchIndex();
      State.stats = d.stats || {};
      State.activeId = d.active_account_id || (State.accounts.find(a => a.active) || {}).id || null;
      State.openBrowsers = d.open_browsers || {};
      State.guiAvailable = d.gui_available !== false;
      this.credCache = {};
      if ($('btnOpenBest')) $('btnOpenBest').hidden = !State.guiAvailable;
      if ($('btnQuickLoginTop')) $('btnQuickLoginTop').hidden = !State.guiAvailable;
      this.render();
      this.renderWarn();
      Dashboard.updateNavBadge();
      return true;
    } catch (e) {
      if (State.authOK === false) renderAuthGate();
      else if (!silent) toast('加载失败：' + e.message, 'bad');
      return false;
    }
  },

  async refresh() {
    const ok = await this.load(false, true);
    if (ok) toast('✓ 账号库已刷新并同步云端', 'ok');
  },

  stopTotpTicker() {
    if (this.totpTimer) {
      clearInterval(this.totpTimer);
      this.totpTimer = null;
    }
  },

  ensureTotpTicker() {
    if (this.totpTimer) return;
    this.totpTimer = setInterval(() => {
      const ids = Object.keys(this.totpMap);
      if (!ids.length) {
        this.stopTotpTicker();
        return;
      }
      let expiredAny = false;
      for (const id of ids) {
        const t = this.totpMap[id];
        if (!t) {
          delete this.totpMap[id];
          expiredAny = true;
          continue;
        }
        t.remaining -= 1;
        if (t.remaining <= 0) {
          delete this.totpMap[id];
          expiredAny = true;
        }
      }
      if (!Object.keys(this.totpMap).length) {
        this.stopTotpTicker();
      }
      if (State.page !== 'accounts') return;
      if (expiredAny) {
        this.render();
      } else {
        this.updateTotpDom();
      }
    }, 1000);
  },

  updateTotpDom() {
    for (const [id, t] of Object.entries(this.totpMap)) {
      if (!t) continue;
      const formatted = t.code && t.code.length === 6 ? `${t.code.slice(0, 3)} ${t.code.slice(3)}` : (t.code || '------');
      const sec = Math.max(1, t.remaining || 1);
      const pct = Math.min(100, Math.max(0, (sec / (t.period || 30)) * 100));
      document.querySelectorAll(`[data-totp-code="${id}"]`).forEach(el => { el.textContent = formatted; });
      document.querySelectorAll(`[data-totp-sec="${id}"]`).forEach(el => {
        el.textContent = `${sec}s`;
        el.classList.toggle('urgent', sec <= 6);
      });
      document.querySelectorAll(`[data-totp-bar="${id}"]`).forEach(el => {
        el.style.width = `${pct}%`;
      });
    }
  },

  rebuildSearchIndex() {
    this._searchIndex.clear();
    for (const a of State.accounts || []) {
      const hay = [
        a.email, a.label, a.remark, a.region_hint, a.login_notes, a.id,
        ...(Array.isArray(a.tags) ? a.tags : []),
        (a.fingerprint && a.fingerprint.fp_id) || '',
        (a.isolation && a.isolation.label) || '',
        LOGIN_TYPE_LABELS[a.login_type] || '',
      ].join(' ').toLowerCase();
      this._searchIndex.set(a.id, hay);
    }
  },

  getFilteredList() {
    const q = (this.searchQuery || '').trim().toLowerCase();
    const filter = State.filter || 'all';
    const openMap = State.openBrowsers || {};
    const nowSec = Date.now() / 1000;
    const filtered = State.accounts.filter(a => {
      if (filter === 'open' && !openMap[a.id]) return false;
      if (filter === 'starred' && !a.starred) return false;
      if (filter === 'pending' && !a.pending) return false;
      if (filter === 'proxied' && !(a.proxy && a.proxy.server)) return false;
      if (filter === 'manual_only' && a.allow_api !== false) return false;
      if (filter === 'totp' && !a.has_totp) return false;
      if (filter === 'otp' && !a.verify_url) return false;
      if (filter === 'ok' && (a.pending || !a.enabled || a.ok !== true)) return false;
      if (filter === 'expiring') {
        const isExp = !a.pending && a.enabled && (a.ok === false || (a.expires_at && a.expires_at - nowSec <= 24 * 3600));
        if (!isExp) return false;
      }
      if (filter === 'bad' && (a.pending || !a.enabled || a.ok !== false)) return false;
      if (filter === 'off' && a.enabled) return false;
      if (this.tagFilter && !(Array.isArray(a.tags) && a.tags.includes(this.tagFilter))) return false;
      if (!q) return true;
      let hay = this._searchIndex.get(a.id);
      if (hay === undefined) {
        hay = [
          a.email, a.label, a.remark, a.region_hint, a.login_notes, a.id,
          ...(Array.isArray(a.tags) ? a.tags : []),
          (a.fingerprint && a.fingerprint.fp_id) || '',
          (a.isolation && a.isolation.label) || '',
          LOGIN_TYPE_LABELS[a.login_type] || '',
        ].join(' ').toLowerCase();
        this._searchIndex.set(a.id, hay);
      }
      return hay.includes(q);
    });
    const sortMode = this.sortMode || 'starred';
    return filtered.sort((a, b) => {
      if (sortMode === 'running') {
        const diff = Number(Boolean(openMap[b.id])) - Number(Boolean(openMap[a.id]));
        if (diff) return diff;
      } else if (sortMode === 'quota_desc') {
        const qa = (a.quota && a.quota.found && a.quota.weekly_remaining_pct != null) ? Number(a.quota.weekly_remaining_pct) : -1;
        const qb = (b.quota && b.quota.found && b.quota.weekly_remaining_pct != null) ? Number(b.quota.weekly_remaining_pct) : -1;
        if (qb !== qa) return qb - qa;
      } else if (sortMode === 'expiry_asc') {
        const ea = (!a.pending && a.expires_at) ? Number(a.expires_at) : 9e12;
        const eb = (!b.pending && b.expires_at) ? Number(b.expires_at) : 9e12;
        if (ea !== eb) return ea - eb;
      } else if (sortMode === 'newest') {
        return Number(b.created_at || 0) - Number(a.created_at || 0);
      }
      const starDiff = Number(Boolean(b.starred)) - Number(Boolean(a.starred));
      if (starDiff) return starDiff;
      return Number(Boolean(openMap[b.id])) - Number(Boolean(openMap[a.id]));
    });
  },

  updateFilterCounts() {
    const all = State.accounts;
    const openMap = State.openBrowsers || {};
    const nowSec = Date.now() / 1000;
    const counts = {
      all: all.length,
      open: all.filter(a => Boolean(openMap[a.id])).length,
      starred: all.filter(a => a.starred).length,
      pending: all.filter(a => a.pending).length,
      proxied: all.filter(a => Boolean(a.proxy && a.proxy.server)).length,
      manual_only: all.filter(a => a.allow_api === false).length,
      totp: all.filter(a => a.has_totp).length,
      otp: all.filter(a => a.verify_url).length,
      ok: all.filter(a => !a.pending && a.enabled && a.ok === true).length,
      expiring: all.filter(a => !a.pending && a.enabled && (a.ok === false || (a.expires_at && a.expires_at - nowSec <= 24 * 3600))).length,
      bad: all.filter(a => !a.pending && a.enabled && a.ok === false).length,
      off: all.filter(a => !a.enabled).length,
    };
    Object.entries(counts).forEach(([k, v]) => {
      const el = document.querySelector(`#accFilter [data-cnt="${k}"]`);
      if (el) el.textContent = v;
    });
    if ($('accCount')) $('accCount').textContent = all.length;
  },

  renderRunningBrowsers() {
    const bar = $('runningBrowsersBar');
    if (!bar) return;
    const entries = Object.values(State.openBrowsers || {});
    if (!entries.length) {
      bar.hidden = true;
      bar.innerHTML = '';
      return;
    }
    bar.hidden = false;
    const chips = entries.map(b => {
      const shortLabel = (b.label || b.email || b.account_id || '').slice(0, 22);
      const dotColor = b.color || '#10b981';
      return `<span class="rb-chip">
        <button type="button" class="rb-chip-focus" onclick="Accounts.openBrowser(${escJsAttr(b.account_id)})" title="点击切到该独立 Chrome 窗口前台">
          <span class="color-dot" style="background:${esc(dotColor)}"></span>
          <span class="mask-sensitive">${esc(shortLabel)}</span>
          ${b.fp_id ? `<span class="text-muted mono" style="font-size:10.5px">${esc(b.fp_id)}</span>` : ''}
        </button>
        <button type="button" class="rb-chip-act" onclick="Accounts.syncBrowser(${escJsAttr(b.account_id)})" title="同步此窗口最新 Cookie">↻</button>
        <button type="button" class="rb-chip-act danger" onclick="Accounts.closeBrowser(${escJsAttr(b.account_id)})" title="同步并关闭该窗口">×</button>
      </span>`;
    }).join('');
    bar.innerHTML = `
      <div class="rb-list">
        <span class="rb-title"><span class="rb-pulse"></span>独立浏览器运行中 (${entries.length})</span>
        ${chips}
      </div>
      <button type="button" class="btn-ghost btn-xs" onclick="Accounts.closeAllBrowsers()">全部关闭</button>`;
  },

  renderTagBar() {
    const bar = $('accTagBar');
    if (!bar) return;
    const counts = {};
    State.accounts.forEach(a => {
      (a.tags || []).forEach(t => { counts[t] = (counts[t] || 0) + 1; });
    });
    const tags = Object.keys(counts).sort((a, b) => counts[b] - counts[a]);
    if (!tags.length) {
      bar.hidden = true;
      bar.innerHTML = '';
      if (this.tagFilter) this.tagFilter = '';
      return;
    }
    bar.hidden = false;
    bar.innerHTML = `<button class="vault-pill ${!this.tagFilter ? 'on' : ''}" onclick="Accounts.setTagFilter('')">🏷 全部标签</button>`
      + tags.map(t => `<button class="vault-pill ${this.tagFilter === t ? 'on' : ''}" onclick="Accounts.setTagFilter(${escJsAttr(t)})">#${esc(t)} <span class="vp-cnt">${counts[t]}</span></button>`).join('');
  },

  setTagFilter(tag) {
    this.tagFilter = this.tagFilter === tag ? '' : tag;
    this.render();
  },

  render() {
    this.applyPrivacyMask();
    this.renderRunningBrowsers();
    this.updateFilterCounts();
    this.renderTagBar();
    const list = this.getFilteredList();
    const gridEl = $('vaultGrid');
    const listCard = $('vaultListCard');
    const batchBar = $('vaultBatchBar');
    const checkTh = $('vaultListCheckTh');

    // 同步批量栏状态
    if (batchBar) batchBar.hidden = !this.batchMode;
    if ($('batchSelectedCnt')) $('batchSelectedCnt').textContent = this.selectedIds.size;
    if ($('btnBatchMode')) $('btnBatchMode').classList.toggle('btn-primary', this.batchMode);
    if (checkTh) checkTh.hidden = !this.batchMode;
    if ($('accSort')) $('accSort').value = this.sortMode;

    // 同步视图切换按钮
    $$('#accViewMode button[data-v]').forEach(b => {
      b.classList.toggle('on', b.dataset.v === this.viewMode);
    });

    if (this.viewMode === 'card') {
      if (gridEl) gridEl.hidden = false;
      if (listCard) listCard.hidden = true;
      this.renderCards(list);
    } else {
      if (gridEl) gridEl.hidden = true;
      if (listCard) listCard.hidden = false;
      this.renderTable(list);
    }
  },

  isolationPillHtml(a) {
    const iso = a.isolation || {};
    const fpId = (a.fingerprint && a.fingerprint.fp_id) || iso.fp_id || '独立指纹';
    const level = iso.level || 'medium';
    const icon = level === 'high' ? '🛡' : level === 'warn' ? '⚠️' : '🔒';
    const txt = iso.label || '独立环境';
    return `<button type="button" class="iso-pill-btn ${esc(level)}" onclick="Accounts.openEnvironment(${escJsAttr(a.id)})" title="点击查看/管理该账号的独立防关联浏览器指纹、缓存与代理隔离">
      ${icon} ${esc(txt)} · <span class="mono">${esc(fpId)}</span>
    </button>`;
  },

  statusBadgeHtml(a) {
    const isOpen = Boolean(State.openBrowsers && State.openBrowsers[a.id]);
    const meta = a.session_meta || {};
    if (!a.enabled) return '<span class="badge mute">已禁用</span>';
    if (isOpen) return '<span class="badge ok">Chrome 运行中</span>';
    if (a.pending) return '<span class="badge info">待登录</span>';
    if (a.ok === true) return '<span class="badge ok">● 可用</span>';
    if (a.ok === false) return '<span class="badge bad">● 异常</span>';
    if (meta.status === 'unavailable') return '<span class="badge warn">未分配</span>';
    return '<span class="badge warn">已存Cookie</span>';
  },

  totpPillHtml(a) {
    if (!a.has_totp) return '';
    const t = this.totpMap[a.id];
    if (!t || !t.code) {
      return `<button type="button" class="vault-quick-btn" onclick="Accounts.copyLiveTotp(${escJsAttr(a.id)})" title="按需计算并一键复制当前 6 位 2FA 验证码">🔐 获取 2FA 码</button>`;
    }
    const code = t.code.length === 6 ? `${t.code.slice(0, 3)} ${t.code.slice(3)}` : t.code;
    const sec = Math.max(1, t.remaining);
    const pct = Math.min(100, Math.max(0, (sec / (t.period || 30)) * 100));
    return `<button type="button" class="vault-totp-btn" onclick="Accounts.copyLiveTotp(${escJsAttr(a.id)})" title="点击再次复制，倒计时结束后自动恢复静止">
      <span class="vault-totp-code" data-totp-code="${esc(a.id)}">${esc(code)}</span>
      <span class="vault-totp-sec ${sec <= 6 ? 'urgent' : ''}" data-totp-sec="${esc(a.id)}">${sec}s</span>
      <span class="vault-totp-bar" data-totp-bar="${esc(a.id)}" style="width:${pct}%"></span>
    </button>`;
  },

  otpBoxHtml(a) {
    const res = this.otpResultMap[a.id];
    if (!res) return '';
    if (res.loading) {
      return `<div class="vault-otp-box"><div class="flex items-center gap-2"><span class="spinner" style="border-color:rgba(29,78,216,.25);border-top-color:var(--primary)"></span>正在请求接码链接读取最新邮件…</div></div>`;
    }
    if (res.error) {
      return `<div class="vault-otp-box" style="border-color:rgba(239,68,68,.35)">
        <div class="flex items-center justify-between gap-2">
          <span style="color:var(--danger);font-weight:600">拉取失败：${esc(res.error)}</span>
          <button type="button" class="btn-ghost btn-xs" onclick="Accounts.clearOtpResult(${escJsAttr(a.id)})">关闭</button>
        </div>
      </div>`;
    }
    const codesHtml = (res.codes && res.codes.length)
      ? res.codes.map(c => `<button type="button" class="btn-primary btn-xs mono" style="font-size:13px;letter-spacing:1.5px" onclick="Accounts.copyText(${escJsAttr(c)},${escJsAttr('验证码 ' + c + ' 已复制')})">复制 ${esc(c)}</button>`).join('')
      : '<span class="badge warn">未自动识别 6 位码</span>';
    return `<div class="vault-otp-box">
      <div class="flex items-center justify-between gap-2" style="flex-wrap:wrap">
        <div class="flex items-center gap-2" style="flex-wrap:wrap">${codesHtml}</div>
        <div class="flex items-center gap-2">
          <button type="button" class="btn-ghost btn-xs" onclick="Accounts.fetchOtp(${escJsAttr(a.id)})">重新拉取</button>
          <button type="button" class="btn-ghost btn-xs" onclick="Accounts.clearOtpResult(${escJsAttr(a.id)})">收起</button>
        </div>
      </div>
      <div class="text-muted mono" style="font-size:11px;line-height:1.5;word-break:break-all;max-height:72px;overflow:auto">${esc(res.preview || '')}</div>
    </div>`;
  },

  quotaStripHtml(a) {
    const q = a.quota || {};
    const loading = this.quotaLoadingIds.has(a.id);
    if (q.found) {
      const pct = q.weekly_used_pct;
      const remain = q.weekly_remaining_pct != null
        ? q.weekly_remaining_pct
        : (pct != null ? Math.max(0, 100 - pct) : null);
      const remainTxt = remain != null
        ? `${Number.isInteger(remain) ? remain : Number(remain).toFixed(1)}%`
        : '—';
      const extraTxt = q.extra_left_text || q.extra_left || '无';
      const barCls = pct == null ? '' : pct < 50 ? '' : pct < 80 ? 'warn' : 'bad';
      return `<div class="vault-quota-strip">
        <div class="vault-quota-head">
          <div class="vault-quota-nums" style="flex:1">
            <span>${q.plan ? `<span class="badge mute" style="padding:1px 6px;font-size:10px;margin-right:4px">${esc(q.plan)}</span>` : ''}本周剩 <b class="mono" style="color:var(--primary)">${esc(remainTxt)}</b>${q.weekly_reset ? ` <span class="text-muted">(${esc(q.weekly_reset)}重置)</span>` : ''}</span>
            <span>额外 <b class="mono">${esc(extraTxt)}</b></span>
          </div>
          <button type="button" class="quota-refresh-btn" ${loading ? 'disabled' : ''} onclick="Accounts.quota(${escJsAttr(a.id)})" title="重新向 muse.ai 查询最新额度">${loading ? '查询中…' : '↻'}</button>
        </div>
        <div class="quota-bar" style="height:5px"><div class="quota-fill ${barCls}" style="width:${Math.min(pct ?? 0, 100)}%"></div></div>
      </div>`;
    }
    if (!a.pending) {
      return `<div class="vault-quota-strip" style="flex-direction:row;align-items:center;justify-content:space-between">
        <span class="text-muted" style="font-size:11.5px">每周剩余与额外额度尚未查询</span>
        <button type="button" class="quota-refresh-btn" ${loading ? 'disabled' : ''} onclick="Accounts.quota(${escJsAttr(a.id)})">${loading ? '查询中…' : '查询额度'}</button>
      </div>`;
    }
    return '';
  },

  renderCardItemHtml(a) {
    const isSelected = this.selectedIds.has(a.id);
    const isOpen = Boolean(State.openBrowsers && State.openBrowsers[a.id]);
    const isActive = a.id === State.activeId;
    const emailDisplay = a.email || a.label;
    const ltypeText = LOGIN_TYPE_LABELS[a.login_type] || '';
    const noteText = a.remark || a.login_notes || (a.note && !a.pending ? a.note : '');

    return `<div class="vault-card${isSelected ? ' is-selected' : ''}${isOpen ? ' is-running' : ''}${!a.enabled ? ' is-disabled' : ''}" data-acc-id="${esc(a.id)}">
      <div class="vault-head">
        <div class="vault-title-wrap">
          ${this.batchMode ? `<input type="checkbox" ${isSelected ? 'checked' : ''} onclick="Accounts.toggleSelect(${escJsAttr(a.id)}, this.checked, event)" title="支持按住 Shift 区间连选" style="width:16px;height:16px;cursor:pointer;flex-shrink:0">` : ''}
          <button type="button" class="star-btn ${a.starred ? 'on' : ''}" onclick="Accounts.toggleStar(${escJsAttr(a.id)})" title="${a.starred ? '取消置顶收藏' : '置顶收藏'}">${a.starred ? '★' : '☆'}</button>
          ${a.color ? `<span class="color-dot" style="background:${esc(a.color)}"></span>` : ''}
          <button type="button" class="vault-email-btn mask-sensitive" onclick="Accounts.copyText(${escJsAttr(emailDisplay)},'账号邮箱已复制')" title="点击直接复制：${esc(emailDisplay)}">${esc(emailDisplay)}</button>
        </div>
        <div class="vault-badges">
          ${isActive ? '<span class="badge ok" title="当前指定为 OpenAI API (/v1/*) 主用账号">API 主号</span>' : ''}
          ${a.region_hint ? `<span class="badge warn">${esc(a.region_hint)}</span>` : ''}
          ${this.statusBadgeHtml(a)}
        </div>
      </div>

      <div class="vault-cred-row">
        <button type="button" class="vault-quick-btn" onclick="Accounts.copyText(${escJsAttr(emailDisplay)},'邮箱已复制')">复制邮箱</button>
        ${a.has_password ? `<button type="button" class="vault-quick-btn" onclick="Accounts.copyPassword(${escJsAttr(a.id)})">复制密码</button>` : ''}
        ${this.totpPillHtml(a)}
        ${a.verify_url ? `<button type="button" class="vault-quick-btn" onclick="Accounts.fetchOtp(${escJsAttr(a.id)})">一键收码</button>` : ''}
        ${safeHttpUrl(a.verify_url) ? `<a class="vault-quick-btn" href="${esc(safeHttpUrl(a.verify_url))}" target="_blank" rel="noopener noreferrer">打开链接 ↗</a>` : ''}
      </div>

      ${this.otpBoxHtml(a)}
      ${this.quotaStripHtml(a)}

      <div class="vault-meta-line">
        ${this.isolationPillHtml(a)}
        ${a.allow_api === false ? `<button type="button" class="badge info" style="border:none;cursor:pointer" onclick="Accounts.toggleAllowApi(${escJsAttr(a.id)})" title="点击切换是否允许 API 自动调度">🛡 仅手工自用</button>` : ''}
        ${a.cooldown_active ? `<button type="button" class="badge bad" style="border:none;cursor:pointer" onclick="Accounts.clearCooldown(${escJsAttr(a.id)})" title="${esc(a.cooldown_reason || '点击手动解除冷却')}">🧊 冷却 ${a.cooldown_minutes_left}m</button>` : ''}
        ${a.warmup_active ? `<span class="badge warn" title="新登录 24h 内养号观察期（剩 ${a.warmup_hours_left} 小时），API 轮转已默认优先避开">🌱 养号期</span>` : ''}
        ${(a.tags || []).map(t => `<button type="button" class="badge info" style="border:none;cursor:pointer" onclick="Accounts.setTagFilter(${escJsAttr(t)})" title="点击按此标签筛选">#${esc(t)}</button>`).join('')}
        ${ltypeText ? `<span class="badge mute">${esc(ltypeText)}</span>` : ''}
        ${a.label && a.email && a.label !== a.email ? `<span class="badge mute mask-sensitive">${esc(a.label)}</span>` : ''}
        ${!a.pending ? this.expiryBadge(a) : ''}
      </div>

      <div class="vault-foot">
        <button type="button" class="vault-note-btn mask-sensitive" onclick="Accounts.quickEditRemark(${escJsAttr(a.id)})" title="点击快速编辑备注与分组标签：${esc(noteText)}">${esc(noteText || '点击添加备注 / 分组标签…')}</button>
        <div class="vault-foot-acts">
          ${a.pending
            ? (State.guiAvailable
              ? `${a.email ? `<button class="btn-ghost btn-xs" onclick="Accounts.startAutoLogin(${escJsAttr(a.id)})" title="自动识别密码+2FA / 接码链接 / 邮箱验证码协同登录">🤖 自动登录</button>` : ''}<button class="btn-primary btn-xs" onclick="Accounts.reloginQuick(${escJsAttr(a.id)})">独立窗口登录</button>`
              : `<button class="btn-primary btn-xs" onclick="Accounts.startAutoLogin(${escJsAttr(a.id)})">🤖 云端自动登录</button>`)
            : (State.guiAvailable
              ? `<button class="btn-primary btn-xs" onclick="Accounts.openBrowser(${escJsAttr(a.id)})">${isOpen ? '切到窗口' : '打开独立浏览器'}</button><button type="button" class="btn-ghost btn-xs" onclick="Accounts.logoutAccount(${escJsAttr(a.id)})" title="一键退出登录并转为待登录（保留凭据/指纹/代理）">退出</button>`
              : `<button class="btn-primary btn-xs" onclick="Accounts.quota(${escJsAttr(a.id)})">📊 刷新额度</button><button type="button" class="btn-ghost btn-xs" onclick="Accounts.logoutAccount(${escJsAttr(a.id)})" title="一键退出登录并转为待登录（保留凭据/指纹/代理）">退出</button>`)}
          <button class="btn-ghost btn-xs" onclick="Accounts.openMore(${escJsAttr(a.id)})" title="更多操作">···</button>
        </div>
      </div>
    </div>`;
  },

  patchAccountNode(id) {
    const acc = State.accounts.find(a => a.id === id);
    if (!acc) return false;
    if (this.viewMode === 'card') {
      const grid = $('vaultGrid');
      const node = grid && grid.querySelector(`.vault-card[data-acc-id="${CSS.escape(id)}"]`);
      if (node) {
        const tmp = document.createElement('div');
        tmp.innerHTML = this.renderCardItemHtml(acc);
        if (tmp.firstElementChild) {
          node.replaceWith(tmp.firstElementChild);
          return true;
        }
      }
    }
    this.render();
    return false;
  },

  renderCards(list) {
    const grid = $('vaultGrid');
    if (!grid) return;
    if (!list.length) {
      const emptyMsg = State.accounts.length
        ? '当前搜索或筛选条件下没有匹配的账号'
        : '账号库还是空的，点击右上角「+ 粘贴登记卡密」即可一键整理入库';
      grid.innerHTML = `<div class="card" style="grid-column:1/-1">
        <div class="empty-state" style="padding:40px 16px">
          <h3>${State.accounts.length ? '无匹配账号' : '还没有登记 Muse 账号'}</h3>
          <p>${emptyMsg}</p>
          ${!State.accounts.length ? `<div style="display:flex;gap:10px;justify-content:center;margin-top:16px">
            <button class="btn-primary btn-sm" onclick="Import.openCardImport()">+ 粘贴登记卡密</button>
            <button class="btn-ghost btn-sm" onclick="QuickLogin.open()">⚡ Chrome 快登</button>
          </div>` : `<div style="display:flex;gap:10px;justify-content:center;margin-top:14px">
            <button type="button" class="btn-primary btn-sm" onclick="Accounts.resetFilters()">↺ 清空搜索与筛选</button>
          </div>`}
        </div>
      </div>`;
      return;
    }

    grid.innerHTML = list.map(a => this.renderCardItemHtml(a)).join('');
  },

  resetFilters() {
    State.filter = 'all';
    this.tagFilter = '';
    this.searchQuery = '';
    if ($('accSearch')) $('accSearch').value = '';
    if ($('accSearchClear')) $('accSearchClear').hidden = true;
    $$('#accFilter button[data-f], #accFilter .vault-pill[data-f]').forEach(b => b.classList.toggle('on', b.dataset.f === 'all'));
    this.render();
  },

  renderTable(list) {
    const body = $('accBody');
    if (!body) return;
    const cols = this.batchMode ? 6 : 5;
    if (!list.length) {
      body.innerHTML = `<tr><td colspan="${cols}" class="empty">
        ${State.accounts.length ? '当前筛选下没有账号' : '还没有账号，点击右上角「+ 粘贴登记卡密」添加'}
      </td></tr>`;
      return;
    }

    body.innerHTML = list.map(a => {
      const isSelected = this.selectedIds.has(a.id);
      const isOpen = Boolean(State.openBrowsers && State.openBrowsers[a.id]);
      const emailDisplay = a.email || a.label;
      const ltypeText = LOGIN_TYPE_LABELS[a.login_type] || '';
      const subLine = [a.label && a.email && a.label !== a.email ? a.label : '', a.remark || a.login_notes].filter(Boolean).join(' · ');

      return `<tr data-acc-id="${esc(a.id)}">
        ${this.batchMode ? `<td><input type="checkbox" ${isSelected ? 'checked' : ''} onclick="Accounts.toggleSelect(${escJsAttr(a.id)}, this.checked, event)" title="支持按住 Shift 区间连选" style="width:16px;height:16px;cursor:pointer"></td>` : ''}
        <td>
          <div style="display:flex;align-items:center;gap:6px">
            ${a.color ? `<span class="color-dot" style="background:${esc(a.color)}"></span>` : ''}
            <button type="button" class="vault-email-btn mask-sensitive" onclick="Accounts.copyText(${escJsAttr(emailDisplay)},'邮箱已复制')">${esc(emailDisplay)}</button>
          </div>
          ${subLine ? `<div class="text-muted mask-sensitive" style="font-size:11px;margin-top:2px">${esc(subLine.slice(0, 46))}</div>` : ''}
        </td>
        <td>
          <div style="display:flex;gap:4px;flex-wrap:wrap">
            ${ltypeText ? `<span class="badge mute">${esc(ltypeText)}</span>` : ''}
            ${a.region_hint ? `<span class="badge warn">${esc(a.region_hint)}</span>` : ''}
          </div>
        </td>
        <td>
          <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
            ${a.has_password ? `<button type="button" class="btn-ghost btn-xs" onclick="Accounts.copyPassword(${escJsAttr(a.id)})">复制密码</button>` : ''}
            ${this.totpPillHtml(a)}
            ${a.verify_url ? `<button type="button" class="btn-ghost btn-xs" onclick="Accounts.fetchOtp(${escJsAttr(a.id)})">一键收码</button>` : ''}
            ${safeHttpUrl(a.verify_url) ? `<a class="btn-ghost btn-xs" href="${esc(safeHttpUrl(a.verify_url))}" target="_blank" rel="noopener noreferrer" style="text-decoration:none;display:inline-flex;align-items:center">链接 ↗</a>` : ''}
          </div>
          ${this.otpResultMap[a.id] ? `<div class="mt-2">${this.otpBoxHtml(a)}</div>` : ''}
        </td>
        <td>
          <div style="display:flex;gap:4px;flex-wrap:wrap">
            ${this.statusBadgeHtml(a)}
            ${!a.pending ? this.expiryBadge(a) : ''}
          </div>
        </td>
        <td>
          <div class="acts">
            ${a.pending
              ? (State.guiAvailable
                ? `<button class="btn-primary btn-xs" onclick="Accounts.reloginQuick(${escJsAttr(a.id)})">去登录</button>`
                : `<button class="btn-primary btn-xs" onclick="Accounts.startAutoLogin(${escJsAttr(a.id)})">🤖 自动登录</button>`)
              : (State.guiAvailable
                ? `<button class="btn-primary btn-xs" onclick="Accounts.openBrowser(${escJsAttr(a.id)})">${isOpen ? '切到窗口' : '打开 Muse'}</button><button type="button" class="btn-ghost btn-xs" onclick="Accounts.logoutAccount(${escJsAttr(a.id)})" title="一键退出登录并转为待登录">退出</button>`
                : `<button class="btn-primary btn-xs" onclick="Accounts.quota(${escJsAttr(a.id)})">📊 查额度</button><button type="button" class="btn-ghost btn-xs" onclick="Accounts.logoutAccount(${escJsAttr(a.id)})" title="一键退出登录并转为待登录">退出</button>`)}
            <button class="btn-ghost btn-xs" onclick="Accounts.openMore(${escJsAttr(a.id)})">···</button>
          </div>
        </td>
      </tr>`;
    }).join('');
  },

  openMore(id) {
    const a = State.accounts.find(x => x.id === id);
    if (!a) return;
    const isOpen = Boolean(State.openBrowsers && State.openBrowsers[a.id]);
    const isActive = a.id === State.activeId;
    openModal({
      title: `账号操作：${a.email || a.label}`,
      body: `
        <div class="more-actions-grid">
          <button class="btn-ghost" data-act="env">🛡 独立防关联浏览器环境</button>
          <button class="btn-ghost" data-act="proxy">🌐 独立代理与防关联测速</button>
          <button class="btn-ghost" data-act="allowapi">${a.allow_api === false ? '⚡ 允许参与 API 调度' : '🛡 设为仅手工自用（隔离API）'}</button>
          ${a.cooldown_active ? `<button class="btn-ghost" data-act="clearcd">🧊 解除风控冷却</button>` : ''}
          <button class="btn-ghost" data-act="cred">🔑 查看完整凭证 / 2FA</button>
          <button class="btn-ghost" data-act="edit">✏️ 编辑信息与备注</button>
          <button class="btn-ghost" data-act="autologin">🤖 无头自动登录 / 续期</button>
          ${State.guiAvailable ? `<button class="btn-ghost" data-act="relogin">⚡ 独立窗口快登 / 重登</button>` : ''}
          <button class="btn-ghost" data-act="cookie">🍪 手动粘贴 Cookie</button>
          ${!a.pending ? `<button class="btn-ghost" data-act="quota">📊 查询本周与额外额度</button>` : ''}
          ${!a.pending ? `<button class="btn-ghost" data-act="check">🩺 轻量检测会话</button>` : ''}
          ${!a.pending ? `<button class="btn-ghost" data-act="invite">🎁 查询邀请余额</button>` : ''}
          ${isOpen ? `<button class="btn-ghost" data-act="sync">🔄 同步窗口 Cookie</button>` : ''}
          ${isOpen ? `<button class="btn-ghost" data-act="closewin">⏹ 关闭 Chrome 窗口</button>` : ''}
          ${!a.pending && a.enabled ? `<button class="btn-ghost" data-act="lock">${isActive ? '🔓 解锁自动轮转' : '🔒 锁定为 API 主号'}</button>` : ''}
          ${!a.pending ? `<button class="btn-ghost" data-act="logout">🚪 一键退出成待登录（防多号同时在线）</button>` : ''}
          <button class="btn-ghost" data-act="toggle">${a.enabled ? '⏸ 禁用该账号' : '▶ 启用该账号'}</button>
          <button class="btn-danger" data-act="del">🗑 删除账号与环境</button>
        </div>`,
      footer: '<button class="btn-ghost" data-cancel>关闭</button>',
      onMount(ov, closeFn) {
        ov.querySelector('[data-cancel]').onclick = closeFn;
        ov.querySelectorAll('[data-act]').forEach(btn => {
          btn.onclick = () => {
            const act = btn.dataset.act;
            closeFn();
            if (act === 'env') Accounts.openEnvironment(id);
            else if (act === 'allowapi') Accounts.toggleAllowApi(id);
            else if (act === 'clearcd') Accounts.clearCooldown(id);
            else if (act === 'cred') Accounts.openCredentials(id);
            else if (act === 'edit') Accounts.editMeta(id);
            else if (act === 'proxy') Accounts.openProxy(id);
            else if (act === 'cookie') Accounts.updateCookie(id);
            else if (act === 'autologin') Accounts.startAutoLogin(id);
            else if (act === 'relogin') Accounts.reloginQuick(id);
            else if (act === 'check') Accounts.sessionCheck(id);
            else if (act === 'quota') Accounts.quota(id);
            else if (act === 'invite') Accounts.invite(id);
            else if (act === 'sync') Accounts.syncBrowser(id);
            else if (act === 'closewin') Accounts.closeBrowser(id);
            else if (act === 'lock') Dashboard.switchAccount(isActive ? '' : id);
            else if (act === 'logout') Accounts.logoutAccount(id);
            else if (act === 'toggle') Accounts.toggle(id, !a.enabled);
            else if (act === 'del') Accounts.del(id, a.email || a.label);
          };
        });
      },
    });
  },

  /* ===== 搜索与批量管理 ===== */
  clearSearch() {
    this.searchQuery = '';
    if ($('accSearch')) $('accSearch').value = '';
    if ($('accSearchClear')) $('accSearchClear').hidden = true;
    this.render();
  },

  toggleBatchMode(force) {
    this.batchMode = typeof force === 'boolean' ? force : !this.batchMode;
    if (!this.batchMode) this.selectedIds.clear();
    this.render();
  },

  /* ===== 云端/后台无头全自动登录（智能分流密码/验证码 + 人工补码协同） & 新批量工具 ===== */
  async startAutoLogin(id, mode = 'auto') {
    const acc = State.accounts.find(a => a.id === id);
    const lbl = (acc && (acc.email || acc.label)) || id;
    try {
      const job = await api(`/admin/accounts/${id}/auto-login`, {
        method: 'POST',
        body: JSON.stringify({ mode }),
      });
      this.openAutoLoginProgressModal(job.job_id, `🤖 自动登录：${lbl}`, false, { accountId: id, mode: job.mode || mode, modeLabel: job.mode_label || '' });
    } catch (e) {
      toast('无法启动自动登录：' + e.message, 'bad');
    }
  },

  async batchAutoLoginPending() {
    const cands = State.accounts.filter(a => a.pending && a.email && (a.has_password || a.verify_url));
    if (!cands.length) {
      return toast('当前没有包含邮箱与密码/接码链接的待登录账号', 'warn');
    }
    const riskWarn = cands.length > 5
      ? `\n\n⚠️ 防封高危预警：当前待登录号共 ${cands.length} 个！在同一 IP 节点下短时间集中登录超过 5 个账号，极易触发 Meta 自拍验证或连坐封号。\n建议改用「批量管理」每次只勾选 3~5 个分批登录（其余保持待登录冷备）。`
      : '';
    if (!await confirmDialog(`将为 ${cands.length} 个待登录账号启动后台顺序自动登录（自动区分密码+2FA 与接码链接，每号间隔 6~12 秒）。${riskWarn}\n\n确认继续？`, { title: '🤖 批量自动登录待登号', danger: cands.length > 5 })) return;
    try {
      const job = await api('/admin/accounts/batch/auto-login', {
        method: 'POST',
        body: JSON.stringify({ account_ids: cands.map(a => a.id) }),
      });
      this.openAutoLoginProgressModal(job.job_id, `🤖 批量自动登录（共 ${job.total} 个）`, true);
    } catch (e) {
      toast('启动批量自动登录失败：' + e.message, 'bad');
    }
  },

  async batchAutoLoginSelected() {
    const ids = Array.from(this.selectedIds);
    if (!ids.length) return toast('请先勾选至少一个账号', 'warn');
    if (ids.length > 5) {
      const ok = await confirmDialog(
        `⚠️ 防封高危预警：你一次勾选了 ${ids.length} 个账号进行批量自动登录。\n同一节点 IP 短时间高频登录大量账号极易触发 Meta 自拍认证或连坐封禁！\n建议每条节点每天新登 ≤ 3~5 个号并间隔数分钟，确定仍要全部执行？`,
        { title: '高并发登录风控提醒', danger: true }
      );
      if (!ok) return;
    }
    try {
      const r = await api('/admin/accounts/batch/action', {
        method: 'POST',
        body: JSON.stringify({ account_ids: ids, action: 'auto_login' }),
      });
      if (r.job && r.job.job_id) {
        this.openAutoLoginProgressModal(r.job.job_id, `🤖 批量自动登录（共 ${r.job.total} 个）`, true);
      } else {
        toast(r.message || '已启动批量自动登录', 'ok');
      }
    } catch (e) {
      toast('批量自动登录失败：' + e.message, 'bad');
    }
  },

  openAutoLoginProgressModal(jobId, title, isBatch, meta = {}) {
    let timer = null;
    const altMode = meta.mode === 'password' ? 'otp' : 'password';
    const altLabel = meta.mode === 'password' ? '改用验证码模式重试' : '改用密码模式重试';
    openModal({
      title,
      wide: isBatch,
      body: `
        ${!isBatch && meta.modeLabel ? `<div style="margin-bottom:8px;display:flex;align-items:center;gap:8px;flex-wrap:wrap"><span class="badge info">识别策略：${esc(meta.modeLabel)}</span><span class="text-muted" style="font-size:11.5px">支持中/英/日多语言自动识别与密码/验证码分支自动切换</span></div>` : ''}
        <div class="hint mb-2" id="alStageText">正在启动隔离指纹无头浏览器…</div>
        <div class="task-progress mb-3"><div class="task-progress-fill" id="alProgBar" style="width:10%"></div></div>
        <div id="alManualCodeBox" class="preview-item mb-3" hidden>
          <div style="font-weight:700;font-size:12.5px;margin-bottom:6px">✉️ 请输入邮箱收到的 6 位验证码</div>
          <div class="copyline">
            <input type="text" id="alManualCodeInput" class="mono" placeholder="例如：123456" autocomplete="one-time-code" inputmode="numeric">
            <button type="button" class="btn-primary btn-sm" id="alManualCodeSubmit">提交验证码</button>
          </div>
        </div>
        <div id="alPageHint" class="text-muted" style="font-size:11.5px;margin-bottom:8px" hidden></div>
        <div id="alBatchItems" class="preview-list" ${isBatch ? '' : 'hidden'}></div>
        <div id="alErrBox" class="hint" style="color:var(--danger)" hidden></div>`,
      footer: `
        ${!isBatch && meta.accountId ? `<button class="btn-ghost btn-sm" id="alSwitchModeBtn" hidden>${esc(altLabel)}</button>` : ''}
        <button class="btn-primary" data-close>后台运行 / 关闭</button>`,
      onMount(ov, closeFn) {
        const stop = () => { if (timer) { clearInterval(timer); timer = null; } };
        const closeAndStop = () => { stop(); closeFn(); };
        ov.querySelector('[data-close]').onclick = closeAndStop;
        const origClose = ov.querySelector('.modal-close');
        if (origClose) origClose.onclick = closeAndStop;

        const swBtn = ov.querySelector('#alSwitchModeBtn');
        if (swBtn && meta.accountId) {
          swBtn.onclick = () => {
            closeAndStop();
            Accounts.startAutoLogin(meta.accountId, altMode);
          };
        }

        const codeInp = ov.querySelector('#alManualCodeInput');
        const codeBtn = ov.querySelector('#alManualCodeSubmit');
        const submitManual = async () => {
          const val = (codeInp?.value || '').trim();
          if (!val) return toast('请先输入验证码', 'warn');
          if (codeBtn) codeBtn.disabled = true;
          try {
            await api(`/admin/auto-login/${jobId}/code`, {
              method: 'POST',
              body: JSON.stringify({ code: val }),
            });
            if (codeInp) codeInp.value = '';
            const box = ov.querySelector('#alManualCodeBox');
            if (box) box.hidden = true;
            toast('✓ 验证码已发送给云端浏览器，正在自动完成登录…', 'ok');
          } catch (e) {
            toast('提交失败：' + e.message, 'bad');
          } finally {
            if (codeBtn) codeBtn.disabled = false;
          }
        };
        if (codeBtn) codeBtn.onclick = submitManual;
        if (codeInp) codeInp.onkeydown = (e) => { if (e.key === 'Enter') submitManual(); };

        let pollInFlight = false;
        const poll = async () => {
          if (!document.body.contains(ov)) { stop(); return; }
          if (pollInFlight) return;
          pollInFlight = true;
          try {
            const j = await api(`/admin/auto-login/${jobId}`);
            if (!document.body.contains(ov)) { stop(); return; }
            const stEl = ov.querySelector('#alStageText');
            const barEl = ov.querySelector('#alProgBar');
            const errEl = ov.querySelector('#alErrBox');
            const hintEl = ov.querySelector('#alPageHint');
            const codeBox = ov.querySelector('#alManualCodeBox');
            const itemsEl = ov.querySelector('#alBatchItems');
            if (stEl) stEl.textContent = j.stage || '执行中…';
            if (barEl) barEl.style.width = `${Math.max(5, Math.min(100, j.progress || 10))}%`;
            if (hintEl && j.page_hint) {
              hintEl.hidden = false;
              hintEl.textContent = '页面实时内容：' + j.page_hint;
            }
            if (codeBox) {
              const needCode = j.status === 'waiting_code';
              const wasHidden = codeBox.hidden;
              codeBox.hidden = !needCode;
              if (needCode && wasHidden && codeInp) setTimeout(() => codeInp.focus(), 60);
            }
            if (isBatch && itemsEl && Array.isArray(j.items)) {
              itemsEl.innerHTML = j.items.map(it => `
                <div class="preview-item" style="display:flex;justify-content:space-between;gap:8px;font-size:12px">
                  <span class="mono">${esc(it.label)}</span>
                  <span class="badge ${it.ok ? 'ok' : 'bad'}">${it.ok ? '✓ 成功' : '✕ ' + esc(it.message || '失败')}</span>
                </div>`).join('');
            }
            if (j.status === 'succeeded' || j.status === 'partial' || j.status === 'failed') {
              stop();
              if (codeBox) codeBox.hidden = true;
              if (j.error && errEl) {
                errEl.hidden = false;
                errEl.textContent = j.error;
              }
              if (j.status === 'failed' && swBtn) swBtn.hidden = false;
              toast(j.status === 'failed' ? ('自动登录失败：' + (j.error || j.stage)) : ('✓ ' + (j.stage || '自动登录完成')), j.status === 'failed' ? 'bad' : 'ok');
              Accounts.load();
            }
          } catch (e) {
            stop();
          } finally {
            pollInFlight = false;
          }
        };
        poll();
        timer = setInterval(poll, 1800);
      },
      onClose() {
        if (timer) { clearInterval(timer); timer = null; }
      },
    });
  },

  async batchCheckQuota() {
    const ids = Array.from(this.selectedIds);
    if (!ids.length) return toast('请先勾选至少一个账号', 'warn');
    try {
      const r = await api('/admin/accounts/batch/action', {
        method: 'POST',
        body: JSON.stringify({ account_ids: ids, action: 'check_quota' }),
      });
      toast('✓ ' + (r.message || '已启动低频后台查额度'), 'ok');
    } catch (e) {
      toast('批量查额度失败：' + e.message, 'bad');
    }
  },

  batchAddGroupTag() {
    const ids = Array.from(this.selectedIds);
    if (!ids.length) return toast('请先勾选至少一个账号', 'warn');
    openModal({
      title: `批量添加分组标签（已选 ${ids.length} 个）`,
      body: `
        <div class="form-group">
          <label>输入要添加的分组标签名称</label>
          <input type="text" id="bTagInput" placeholder="例如：主力Pro / 日本组 / API池">
        </div>`,
      footer: '<button class="btn-ghost" data-cancel>取消</button><button class="btn-danger btn-sm" data-clear>清空选中标签</button><button class="btn-primary" data-ok>添加标签</button>',
      onMount(ov, closeFn) {
        const inp = ov.querySelector('#bTagInput');
        ov.querySelector('[data-cancel]').onclick = closeFn;
        ov.querySelector('[data-clear]').onclick = async () => {
          try {
            const r = await api('/admin/accounts/batch/action', {
              method: 'POST',
              body: JSON.stringify({ account_ids: ids, action: 'clear_tags' }),
            });
            toast('✓ ' + (r.message || '已清空标签'), 'ok');
            closeFn();
            Accounts.load();
          } catch (e) { toast('操作失败：' + e.message, 'bad'); }
        };
        ov.querySelector('[data-ok]').onclick = async () => {
          const val = (inp.value || '').trim();
          if (!val) return toast('请输入标签名称', 'warn');
          try {
            const r = await api('/admin/accounts/batch/action', {
              method: 'POST',
              body: JSON.stringify({ account_ids: ids, action: 'add_tag', value: val }),
            });
            toast('✓ ' + (r.message || '标签已添加'), 'ok');
            closeFn();
            Accounts.load();
          } catch (e) { toast('操作失败：' + e.message, 'bad'); }
        };
        setTimeout(() => inp.focus(), 80);
      },
    });
  },

  async logoutAccount(id) {
    const acc = State.accounts.find(a => a.id === id);
    const lbl = (acc && (acc.email || acc.label)) || id;
    if (!await confirmDialog(
      `确定将「${lbl}」一键退出登录并转为「待登录」？\n\n将关闭该号独立窗口并清除本地会话 Cookie，但会完整保留邮箱、密码、2FA、接码链接、独立指纹与代理配置；需要时可随时一键重新登录。`,
      { title: '一键退出登录（转为待登录）' }
    )) return;
    try {
      const r = await api(`/admin/accounts/${encodeURIComponent(id)}/logout`, { method: 'POST' });
      notifyDesktopAccountSession('logoutAccountSession', id);
      toast('✓ ' + (r.message || '已退出登录并转为待登录'), 'ok');
      reloadActiveViews();
    } catch (e) {
      toast('退出失败：' + e.message, 'bad');
    }
  },

  async batchLogout() {
    const ids = Array.from(this.selectedIds);
    if (!ids.length) return toast('请先勾选至少一个账号', 'warn');
    const loggedIds = ids.filter(id => {
      const a = State.accounts.find(x => x.id === id);
      return a && !a.pending;
    });
    if (!loggedIds.length) return toast('勾选的账号均已是待登录状态', 'warn');
    if (!await confirmDialog(
      `确定将选中的 ${loggedIds.length} 个已登录账号一键退出并转为「待登录」？\n\n会保留全部卡密凭据、独立指纹与代理，避免多号同时在线风险。`,
      { title: '批量退出登录' }
    )) return;
    try {
      const r = await api('/admin/accounts/batch/action', {
        method: 'POST',
        body: JSON.stringify({ account_ids: loggedIds, action: 'logout' }),
      });
      notifyDesktopAccountSession('logoutAccountSession', loggedIds);
      this.selectedIds.clear();
      this.batchMode = false;
      toast(`✓ 已将 ${r.affected ?? loggedIds.length} 个账号退出为待登录`, 'ok');
      this.load();
    } catch (e) {
      toast('批量退出失败：' + e.message, 'bad');
    }
  },

  async batchClearCooldown() {
    const ids = Array.from(this.selectedIds);
    if (!ids.length) return toast('请先勾选至少一个账号', 'warn');
    try {
      const r = await api('/admin/accounts/batch/action', {
        method: 'POST',
        body: JSON.stringify({ account_ids: ids, action: 'clear_cooldown' }),
      });
      toast('✓ ' + (r.message || '已解除风控冷却'), 'ok');
      this.load();
    } catch (e) {
      toast('解除冷却失败：' + e.message, 'bad');
    }
  },

  toggleSelect(id, checked, ev) {
    const affected = [id];
    if (ev && ev.shiftKey && this.lastSelectedId && this.lastSelectedId !== id) {
      const list = this.getFilteredList();
      const idxA = list.findIndex(a => a.id === this.lastSelectedId);
      const idxB = list.findIndex(a => a.id === id);
      if (idxA !== -1 && idxB !== -1) {
        const [lo, hi] = idxA < idxB ? [idxA, idxB] : [idxB, idxA];
        affected.length = 0;
        for (let i = lo; i <= hi; i++) affected.push(list[i].id);
      }
    }
    for (const tid of affected) {
      if (checked) this.selectedIds.add(tid);
      else this.selectedIds.delete(tid);
      const sel = `[data-acc-id="${CSS.escape(tid)}"]`;
      const node = document.querySelector(this.viewMode === 'card' ? `#vaultGrid ${sel}` : `#accBody ${sel}`);
      if (node) {
        if (this.viewMode === 'card') node.classList.toggle('is-selected', Boolean(checked));
        const cb = node.querySelector('input[type="checkbox"]');
        if (cb) cb.checked = Boolean(checked);
      }
    }
    this.lastSelectedId = id;
    if ($('batchSelectedCnt')) $('batchSelectedCnt').textContent = this.selectedIds.size;
  },

  selectAllVisible(flag) {
    const list = this.getFilteredList();
    if (flag) list.forEach(a => this.selectedIds.add(a.id));
    else this.selectedIds.clear();
    this.render();
  },

  batchTag() {
    const ids = Array.from(this.selectedIds);
    if (!ids.length) return toast('请先勾选账号', 'warn');
    let selectedColor = '__keep__';
    openModal({
      title: `批量修改（已选 ${ids.length} 个账号）`,
      body: `
        <div class="hint mb-3">留空的字段不会修改原有内容。</div>
        <div class="form-row">
          <div class="form-group">
            <label>统一备注</label>
            <input type="text" id="btRemark" placeholder="例如：日本稳定批">
          </div>
          <div class="form-group">
            <label>统一建议节点</label>
            <input type="text" id="btRegion" placeholder="例如：JP / US">
          </div>
        </div>
        <div class="form-group mt-2">
          <label>统一色标（可选）</label>
          <div class="color-swatches" id="btSwatches">
            <button type="button" class="btn-ghost btn-xs on" data-c="__keep__">保持不变</button>
            ${ACCOUNT_COLORS.map(c => `<button type="button" class="color-swatch" data-c="${esc(c.id)}" title="${esc(c.label)}" style="background:${c.hex}"></button>`).join('')}
          </div>
        </div>`,
      footer: '<button class="btn-ghost" data-cancel>取消</button><button class="btn-primary" data-ok>应用修改</button>',
      onMount(ov, closeFn) {
        ov.querySelectorAll('#btSwatches [data-c]').forEach(btn => {
          btn.onclick = () => {
            selectedColor = btn.dataset.c;
            ov.querySelectorAll('#btSwatches [data-c]').forEach(b => b.classList.toggle('on', b === btn));
          };
        });
        ov.querySelector('[data-cancel]').onclick = closeFn;
        ov.querySelector('[data-ok]').onclick = async () => {
          try {
            const r = await api('/admin/accounts/batch', {
              method: 'POST',
              body: JSON.stringify({
                ids,
                action: 'tag',
                remark: ov.querySelector('#btRemark').value.trim(),
                region_hint: ov.querySelector('#btRegion').value.trim(),
                color: selectedColor,
              }),
            });
            toast(`✓ 已更新 ${r.affected} 个账号`, 'ok');
            closeFn();
            Accounts.load();
          } catch (e) {
            toast('批量更新失败：' + e.message, 'bad');
          }
        };
      },
    });
  },

  async batchDelete() {
    const ids = Array.from(this.selectedIds);
    if (!ids.length) return toast('请先勾选账号', 'warn');
    if (!await confirmDialog(`确定批量删除选中的 ${ids.length} 个账号？此操作不可撤销。`, { danger: true, title: '批量删除账号' })) return;
    try {
      const r = await api('/admin/accounts/batch', {
        method: 'POST',
        body: JSON.stringify({ ids, action: 'delete' }),
      });
      notifyDesktopAccountSession('closeAccountSession', ids);
      this.selectedIds.clear();
      this.batchMode = false;
      toast(`✓ 已删除 ${r.affected} 个账号`, 'ok');
      reloadActiveViews();
    } catch (e) {
      toast('批量删除失败：' + e.message, 'bad');
    }
  },

  async exportCards(selectedOnly = false) {
    const ids = selectedOnly ? Array.from(this.selectedIds) : this.getFilteredList().map(a => a.id);
    if (!ids.length) return toast('没有可导出的账号', 'warn');
    try {
      const r = await api('/admin/accounts/export-cards', {
        method: 'POST',
        body: JSON.stringify({ ids }),
      });
      openModal({
        title: `精简卡密导出（共 ${r.count} 个）`,
        wide: true,
        body: `
          <div class="hint mb-2">已去除教程噪音，按统一格式整理，可直接复制保存或发给其他终端导入：</div>
          <textarea id="expCardsArea" class="paste-area" style="min-height:220px" readonly>${esc(r.text || '')}</textarea>`,
        footer: `
          <button class="btn-ghost" data-dl>下载 .txt 文件</button>
          <button class="btn-primary" data-copy>一键复制全部</button>
          <button class="btn-ghost" data-cancel>关闭</button>`,
        onMount(ov, closeFn) {
          ov.querySelector('[data-cancel]').onclick = closeFn;
          ov.querySelector('[data-copy]').onclick = () => Accounts.copyText(r.text || '', `已复制 ${r.count} 条卡密`);
          ov.querySelector('[data-dl]').onclick = () => {
            const blob = new Blob([r.text || ''], { type: 'text/plain;charset=utf-8' });
            downloadBlob(blob, `muse-cards-${new Date().toISOString().slice(0, 10)}.txt`);
          };
        },
      });
    } catch (e) {
      toast('导出失败：' + e.message, 'bad');
    }
  },

  expiryBadge(a) {
    if (a.pending) return '<span class="badge info">未登录</span>';
    const sessTs = a.session_expires_at;
    const vmlTs = a.expires_at;
    const src = a.expiry_source || (a.expires_estimated ? 'estimated' : (vmlTs ? 'measured' : 'unknown'));
    const srcTag = src === 'measured' ? '实测' : (src === 'estimated' ? '估算' : '未知');
    const primaryTs = vmlTs || sessTs;
    if (!primaryTs) return '<span class="badge mute">有效期未知</span>';
    const left = primaryTs - Date.now() / 1000;
    const tipParts = [];
    if (vmlTs) tipParts.push(`工作区令牌(hatch_vml · ${srcTag})到期：${fmtTime(vmlTs)}`);
    if (sessTs) tipParts.push(`主会话(hatch_sess)到期：${fmtTime(sessTs)}`);
    const tip = tipParts.join(' · ');
    if (left <= 0) {
      return `<span class="badge bad" title="${esc(tip)}">令牌已过期 · ${srcTag}</span>`;
    }
    const hours = left / 3600;
    let durTxt;
    if (hours >= 24) {
      const days = hours / 24;
      durTxt = `${days >= 10 ? Math.round(days) : days.toFixed(1)}天`;
    } else if (hours >= 1) {
      durTxt = `${Math.floor(hours)}小时`;
    } else {
      durTxt = `${Math.max(1, Math.floor(left / 60))}分钟`;
    }
    const cls = hours < 6 ? 'bad' : (hours < 24 ? 'warn' : 'ok');
    return `<span class="badge ${cls}" title="${esc(tip)}">令牌剩 ${durTxt} · ${srcTag}</span>`;
  },

  async triggerAutoReloginSweep() {
    toast('正在扫描临期/失效账号并执行无头自动续登…');
    try {
      const r = await api('/admin/cookies/auto-relogin/run', { method: 'POST', body: '{}' });
      if (r.busy) return toast(r.message || '已有续登任务运行中', 'warn');
      if (!r.attempted) {
        toast(`当前无需续登的临期可自动登录号（跳过 ${r.skipped_count || 0} 个）`, 'info');
      } else {
        toast(`✓ 续登扫描完成：成功 ${r.succeeded || 0} / 失败 ${r.failed || 0}`, r.failed ? 'warn' : 'ok');
      }
      this.load(true);
    } catch (e) {
      toast('触发自动续登失败：' + e.message, 'bad');
    }
  },

  renderWarn() {
    const now = Date.now() / 1000;
    const soon = State.accounts.filter(a => !a.pending && a.enabled && a.expires_at && a.expires_at - now < 12 * 3600);
    const bar = $('expWarn');
    if (!bar) return;
    if (!soon.length) { bar.hidden = true; return; }
    const dead = soon.filter(a => a.expires_at <= now).length;
    const names = soon.slice(0, 4).map(a => esc(a.label)).join('、') + (soon.length > 4 ? ` 等 ${soon.length} 个` : '');
    $('expWarnText').innerHTML = dead
      ? `⚠️ <b>${dead} 个账号已过期</b>，${soon.length - dead ? `另有 ${soon.length - dead} 个即将过期（${names}）` : names}。建议点「重登」快速更新。`
      : `⏳ <b>${names}</b> 有效期不足 12 小时，建议提前点「重登」或「测会话」续签。`;
    bar.hidden = false;
  },

  go(page) { goPage(page); }
};
