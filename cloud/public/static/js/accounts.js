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
          </div>` : ''}
        </div>
      </div>`;
      return;
    }

    grid.innerHTML = list.map(a => this.renderCardItemHtml(a)).join('');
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
            <button type="button" class="vault-email-btn" onclick="Accounts.copyText(${escJsAttr(emailDisplay)},'邮箱已复制')">${esc(emailDisplay)}</button>
          </div>
          ${subLine ? `<div class="text-muted" style="font-size:11px;margin-top:2px">${esc(subLine.slice(0, 46))}</div>` : ''}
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

        const poll = async () => {
          if (!document.body.contains(ov)) { stop(); return; }
          try {
            const j = await api(`/admin/auto-login/${jobId}`);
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
          }
        };
        poll();
        timer = setInterval(poll, 1800);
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

  go(page) { goPage(page); },

  async openBestBrowser() {
    toast('正在智能挑选余量最高且无同 IP 冲突的最佳账号…');
    try {
      const r = await api('/admin/browsers/open-best', { method: 'POST' });
      toast('✓ ' + (r.message || '已打开最佳可用号'), 'ok');
      reloadActiveViews();
    } catch (e) {
      toast(e.message || '暂无可打开的最佳账号', 'warn');
    }
  },

  async openBrowser(id, skipPreflight = false) {
    if (!skipPreflight) {
      try {
        const pf = await api(`/admin/accounts/${id}/browser/preflight`);
        if (pf && !pf.already_open && !pf.safe && pf.warnings && pf.warnings.length) {
          const conflicts = pf.conflicts || [];
          openModal({
            title: '🛡 防关联启动安全提醒',
            wide: true,
            body: `
              <div class="hint mb-3">检测到以下可能触发同 IP 关联或风控的风险，建议先处理再打开独立浏览器：</div>
              ${pf.warnings.map(w => `
                <div class="audit-finding ${esc(w.level || 'medium')}">
                  <div style="font-weight:700;font-size:13px">${w.level === 'high' ? '⚠️ 高风险提醒' : '💡 风控提示'}</div>
                  <div class="text-muted" style="font-size:12.5px;margin-top:4px">${esc(w.message)}</div>
                </div>`).join('')}`,
            footer: `
              ${conflicts.length ? `<button class="btn-primary" data-close-conflicts>先关闭冲突窗口并打开</button>` : ''}
              <button class="btn-ghost" data-proxy>去配置独立代理</button>
              <button class="btn-ghost" data-force>仍继续打开</button>
              <button class="btn-ghost" data-cancel>取消</button>`,
            onMount(ov, closeFn) {
              ov.querySelector('[data-cancel]').onclick = closeFn;
              ov.querySelector('[data-proxy]').onclick = () => { closeFn(); Accounts.openProxy(id); };
              ov.querySelector('[data-force]').onclick = () => { closeFn(); Accounts.openBrowser(id, true); };
              const cc = ov.querySelector('[data-close-conflicts]');
              if (cc) {
                cc.onclick = async () => {
                  cc.disabled = true;
                  for (const c of conflicts) {
                    try { await api(`/admin/accounts/${c.account_id}/browser/close`, { method: 'POST' }); } catch (e) {}
                  }
                  closeFn();
                  Accounts.openBrowser(id, true);
                };
              }
            },
          });
          return;
        }
      } catch (e) {}
    }
    toast('正在启动独立防关联 Chrome 窗口…');
    try {
      const r = await api(`/admin/accounts/${id}/browser/open`, { method: 'POST' });
      toast('✓ ' + (r.message || '已打开'), 'ok');
      reloadActiveViews();
    } catch (e) {
      toast('打开失败：' + e.message, 'bad');
    }
  },

  async toggleAllowApi(id) {
    const acc = State.accounts.find(a => a.id === id);
    if (!acc) return;
    const prev = acc.allow_api !== false;
    const next = !prev;
    // 乐观更新单卡 DOM，失败回滚
    acc.allow_api = next;
    this.patchAccountNode(id);
    this.updateFilterCounts();
    try {
      await api(`/admin/accounts/${id}`, {
        method: 'PATCH',
        body: JSON.stringify({ allow_api: next }),
      });
      toast(next ? '⚡ 已允许该账号参与 API 调度' : '🛡 已设为「仅手工自用」，API 绝不调度此号', 'ok');
    } catch (e) {
      acc.allow_api = prev;
      this.patchAccountNode(id);
      this.updateFilterCounts();
      toast('切换失败：' + e.message, 'bad');
    }
  },

  async clearCooldown(id) {
    const acc = State.accounts.find(a => a.id === id);
    const prevActive = acc ? acc.cooldown_active : false;
    const prevUntil = acc ? acc.cooldown_until : 0;
    const prevReason = acc ? acc.cooldown_reason : '';
    if (acc) {
      acc.cooldown_active = false;
      acc.cooldown_until = 0;
      acc.cooldown_reason = '';
      this.patchAccountNode(id);
    }
    try {
      await api(`/admin/accounts/${id}/cooldown/clear`, { method: 'POST' });
      toast('✓ 已解除该账号的风控冷却状态', 'ok');
    } catch (e) {
      if (acc) {
        acc.cooldown_active = prevActive;
        acc.cooldown_until = prevUntil;
        acc.cooldown_reason = prevReason;
        this.patchAccountNode(id);
      }
      toast('解除失败：' + e.message, 'bad');
    }
  },

  async batchAllowApi(flag) {
    const ids = Array.from(this.selectedIds);
    if (!ids.length) return toast('请先勾选账号', 'warn');
    try {
      const r = await api('/admin/accounts/batch', {
        method: 'POST',
        body: JSON.stringify({ ids, action: 'set_allow_api', allow_api: Boolean(flag) }),
      });
      toast(`✓ 已将 ${r.affected} 个账号设为${flag ? '允许参与 API' : '仅手工自用（隔离 API）'}`, 'ok');
      this.load();
    } catch (e) {
      toast('操作失败：' + e.message, 'bad');
    }
  },

  openAntiBanGuide() {
    return this.openAntiBanAudit('guide');
  },

  async openAntiBanAudit(initialTab = 'audit') {
    let audit;
    try {
      audit = await api('/admin/antiban/audit');
    } catch (e) {
      return toast('体检失败：' + e.message, 'bad');
    }
    const sc = audit.score ?? 100;
    const scCls = sc >= 85 ? 'good' : sc >= 65 ? 'warn' : 'bad';
    const findings = audit.findings || [];

    const banCauses = [
      {
        sev: 'high',
        tag: '高危 · 频发第一',
        title: '1. IP 污染、跨区跳动与同 IP 集群登录',
        detail: 'Meta 对机房/VPS/公共机场 IP 信任度极低，极易触发 Waitlist 或封控；短时间跨国家切换 IP（Location Flips）或开启 iCloud 专用代理会被判「异地盗号（ATO）」；同一出口 IP 同时活跃超过 3～5 个号，或单日连续登录大量账号，极易触发成批自拍验证与连坐封禁。',
        action: '建议：优先独享/住宅静态 IP；必须多号共用节点时，单日登录 ≤ 3～5 个号、同时在线 ≤ 3～5 个号，且账号长期绑定固定地区节点不乱跳。',
      },
      {
        sev: 'high',
        tag: '高危 · 关联根源',
        title: '2. 浏览器指纹、时区语言冲突与同浏览器串号',
        detail: 'IP 在美国但系统时区是北京时间/语言为 zh-CN，或 WebRTC/DNS 泄露本机真实 IP，会直接拉满风险分；多个号共用同一个 Chrome 配置文件、Cookie、Canvas/WebGL 指纹，会被 Meta 关联图谱（Association Crawler）串成同一控制人，一号异常波及全池。',
        action: '建议：始终通过 Muse Hub 独立防关联窗口访问，确保每个号独立目录 + 独立指纹 + 地区自动对齐时区与语言，禁止在普通浏览器切号。',
      },
      {
        sev: 'high',
        tag: '高危 · Muse 专属雷区',
        title: '3. 开启「自动批准 Skill」与高频 Agent 越权操作',
        detail: '实测社区最高频的 Muse 封号诱因：开启自动批准 Skill 让 Agent 无人值守高频执行网页自动化，易瞬间触发 Meta 安全警报与验证码轰炸；让 Muse 在 Amazon 等强风控电商平台自动下单/抓取，撞上平台「权限墙」后会反向污染 Meta 主号信用；高频轮询额度或无间隔刷接口也会触发反机器人封锁。',
        action: '建议：关闭「自动批准 Skill」，对网页/外部动作保持人工确认；不要用 Muse 自动刷电商或爬虫；额度查询尽量依靠“对话顺带零开窗刷新”，避免短时间全库批量硬刷。',
      },
      {
        sev: 'high',
        tag: '高危 · 新号秒封',
        title: '4. 跳过 24～48 小时养号期直接拉满压榨',
        detail: '新注册、新首次登录或刚换设备/IP 的账号前 24～48 小时处于 Meta 严密观察窗。刚登录就立刻高并发跑 API、高频生图生视频或跑密集自动化任务，极易当场锁号。',
        action: '建议：开启「养号期保护」，新号前 24～48 小时仅轻度手工对话，老号池充足时避免把新号直接投入重负载轮转。',
      },
      {
        sev: 'high',
        tag: '高危 · 支付连坐',
        title: '5. 年龄验证黑卡、预付虚拟卡与跨号支付/账号中心关联',
        detail: 'Muse 要求 18+ 年龄校验（Visa/Mastercard $1 预授权或绑定老 FB/IG 号）。使用黑卡、无 KYC 预付虚拟卡、账单地区不符或预授权失败会直接触发欺诈封禁；多个号共用同一张信用卡、同一个手机号或挂进同一个 Meta Accounts Center，会产生多米诺骨牌式连坐封号。',
        action: '建议：未确认卡源合规前切勿随意绑卡；绝对不要跨号复用同一张卡、手机号或 Meta 账号中心；高价值主力号务必开启「🛡 仅手工自用」与 API 池物理隔离。',
      },
      {
        sev: 'medium',
        tag: '中/高危 · 申诉陷阱',
        title: '6. 触发「自拍视频活体认证（Video Selfie）」后反复硬冲申诉',
        detail: '当 IP 跳动或行为异常触发自拍视频验证时，短时间内反复重传视频、频繁点申诉或切不同 VPN 节点重登，会立刻升级为永久停用（Permanent Disable）并污染当前设备与 IP；非本人资料/批量号通过生物核验的概率极低。',
        action: '建议：主力实名号遇自拍验证只在原固定干净 IP/设备上规范提交一次并等待 24～72 小时；批量号/池子号一旦触发直接标记停用止损，切勿反复硬冲污染同节点其他号。',
      },
      {
        sev: 'medium',
        tag: '中危 · 源头风控',
        title: '7. 垃圾接码号段、批量成品号清扫与邀请码刷量连坐',
        detail: '被滥用的临时邮箱/廉价接码号段与同批机刷注册的成品号，会遭遇 Meta 定期批量清扫；在污染 IP 下用脚本批量互刷 Muse 48 小时邀请码 Token 奖励，会导致邀请人与被邀请人双向封禁。',
        action: '建议：不要拿批量低成本号当主力号存重要数据；严禁同 IP 互刷邀请码；做好「主力自用号 vs 可替换 API 号」分层管理。',
      },
    ];

    const goldenRules = [
      '主力号务必点开「🛡 仅手工自用」，彻底隔离 API 自动轮转与批量脚本。',
      '单节点多号共用时：每天新增登录 ≤ 3～5 个，同一时刻并发活跃 ≤ 3～5 个，切忌一口气连登几十个。',
      '账号地区、代理出口国家、浏览器时区与语言必须一致，绑定好后长期固定，绝不跨国来回跳。',
      '关闭 Muse 内的「自动批准 Skill」，远离电商自动下单/批量网页抓取等越权任务。',
      '新号老老实实度过 24～48 小时养号期，先轻度手工使用再逐步接入负载。',
      '尽量靠 API 对话结束后的「顺带零开窗查额度」更新余量，减少短时间批量硬刷额度。',
      '同一账号不要一边开可见浏览器一边跑 API（保持「窗口互斥保护」开启）。',
      '单号连续报错立即触发熔断冷却（默认 2 次冷却 30 分钟），遇风控切忌死磕重试。',
      '严禁跨号共用信用卡、手机号或 Meta Accounts Center，警惕无 KYC 虚拟卡验证失败。',
      '遇自拍验证切忌换节点反复提交申诉；主力号静待一次结果，批量号直接止损隔离。',
    ];

    const auditTabHtml = `
      <div class="audit-hero">
        <div class="audit-score ${scCls}">${sc}</div>
        <div style="flex:1">
          <div style="font-weight:800;font-size:15px">${sc >= 85 ? '隔离防护良好' : sc >= 65 ? '存在中度关联风险，建议优化' : '存在高危关联风险，建议立即处理'}</div>
          <div class="text-muted" style="font-size:12px;margin-top:4px">
            已登录活跃号 <b>${audit.logged_count}</b> 个 · 运行中独立窗口 <b>${audit.open_browser_count}</b> 个 · 检出风险 <b>${audit.risk_count}</b> 项（高危 ${audit.high_count} / 中危 ${audit.medium_count}）
          </div>
        </div>
      </div>
      ${findings.length ? findings.map(f => `
        <div class="audit-finding ${esc(f.severity)}">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
            <div style="font-weight:700;font-size:13px">
              <span class="badge ${f.severity === 'high' ? 'bad' : f.severity === 'medium' ? 'warn' : 'info'}" style="margin-right:6px">${f.severity === 'high' ? '高危' : f.severity === 'medium' ? '建议' : '提示'}</span>
              ${esc(f.title)}
            </div>
            <div style="display:flex;gap:6px">
              ${f.id === 'starred_api' ? `<button type="button" class="btn-primary btn-xs" data-fix-starred>一键全部设为仅自用</button>` : ''}
              ${(f.id === 'direct_multi' || f.id.startsWith('shared_proxy_') || f.id.startsWith('proxy_pool_cap_')) ? `<button type="button" class="btn-primary btn-xs" data-fix-proxy="${esc((f.accounts || []).map(x => x.id).join(','))}">批量 1对1 绑代理</button>` : ''}
            </div>
          </div>
          <div class="text-muted" style="font-size:12px;margin-top:5px;line-height:1.55">${esc(f.detail)}</div>
          <div style="display:flex;gap:5px;flex-wrap:wrap;margin-top:7px">
            ${(f.accounts || []).slice(0, 8).map(a => `<button type="button" class="badge mute mask-sensitive" style="border:none;cursor:pointer" data-open-env="${esc(a.id)}">${esc(a.label)}</button>`).join('')}
            ${(f.accounts || []).length > 8 ? `<span class="badge mute">…共 ${f.accounts.length} 个</span>` : ''}
          </div>
        </div>`).join('') : '<div class="hint" style="margin:0">✓ 未发现同 IP 关联、跨区代理或未分层风险，当前防护状态非常健康！</div>'}`;

    const guideTabHtml = `
      <div class="hint" style="margin:0 0 12px 0;line-height:1.6">
        <b>⚠️ 为什么要重视 Muse 风控？</b><br>
        Muse（muse.ai）深度接入 Meta 账号体系，风控规则融合了 <b>IP 信誉与登录速率、浏览器设备指纹关联图谱、Agent 自动化越权检测、年龄/支付风控</b> 四道防线。下方整理了全网实测的 <b>7 大核心封号诱因</b> 与 <b>10 条防封保号铁律</b>，供日常运营随时对照避坑。
      </div>
      <div style="display:flex;flex-direction:column;gap:8px">
        ${banCauses.map(c => `
          <div class="audit-finding ${c.sev}" style="margin:0">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
              <div style="font-weight:700;font-size:13px">${esc(c.title)}</div>
              <span class="badge ${c.sev === 'high' ? 'bad' : 'warn'}">${esc(c.tag)}</span>
            </div>
            <div class="text-muted" style="font-size:12px;margin-top:5px;line-height:1.6">${esc(c.detail)}</div>
            <div style="font-size:12px;margin-top:6px;padding:6px 8px;border-radius:6px;background:rgba(16,185,129,.08);color:var(--text);line-height:1.5">
              <b>✅ 避坑做法：</b>${esc(c.action)}
            </div>
          </div>`).join('')}
      </div>
      <div class="preview-item" style="margin-top:12px">
        <div style="font-weight:800;font-size:13px;margin-bottom:8px">🛡 Muse Hub 防封保号 10 条铁律（建议收藏）</div>
        <ol style="margin:0;padding-left:18px;font-size:12px;line-height:1.75;color:var(--text)">
          ${goldenRules.map(r => `<li>${esc(r)}</li>`).join('')}
        </ol>
      </div>`;

    openModal({
      title: '🛡 防封健康体检 & Muse 封号全原因指南',
      wide: true,
      body: `
        <div class="seg mb-3" id="abModalSeg" style="width:100%;display:flex">
          <button type="button" data-ab-tab="audit" class="${initialTab !== 'guide' ? 'on' : ''}" style="flex:1">🩺 实时风险体检（${sc} 分 · ${audit.risk_count} 项）</button>
          <button type="button" data-ab-tab="guide" class="${initialTab === 'guide' ? 'on' : ''}" style="flex:1">📖 Muse 封号全原因与防封手册</button>
        </div>
        <div id="abPaneAudit" style="display:${initialTab !== 'guide' ? 'block' : 'none'}">${auditTabHtml}</div>
        <div id="abPaneGuide" style="display:${initialTab === 'guide' ? 'block' : 'none'}">${guideTabHtml}</div>`,
      footer: `
        <button class="btn-ghost" data-policy>调节防封护盾策略</button>
        <button class="btn-primary" data-close>完成</button>`,
      onMount(ov, closeFn) {
        ov.querySelector('[data-close]').onclick = closeFn;
        const paneAudit = ov.querySelector('#abPaneAudit');
        const paneGuide = ov.querySelector('#abPaneGuide');
        ov.querySelectorAll('[data-ab-tab]').forEach(btn => {
          btn.onclick = () => {
            const tab = btn.dataset.abTab;
            ov.querySelectorAll('[data-ab-tab]').forEach(b => b.classList.toggle('on', b === btn));
            if (paneAudit) paneAudit.style.display = tab === 'audit' ? 'block' : 'none';
            if (paneGuide) paneGuide.style.display = tab === 'guide' ? 'block' : 'none';
          };
        });
        ov.querySelector('[data-policy]').onclick = () => {
          closeFn();
          goPage('dashboard');
          history.replaceState({}, '', '#dashboard');
          setTimeout(() => $('antibanPolicyCard')?.scrollIntoView({ behavior: 'smooth', block: 'center' }), 100);
        };
        ov.querySelectorAll('[data-open-env]').forEach(btn => {
          btn.onclick = () => { closeFn(); Accounts.openEnvironment(btn.dataset.openEnv); };
        });
        const fixStar = ov.querySelector('[data-fix-starred]');
        if (fixStar) {
          fixStar.onclick = async () => {
            const f = findings.find(x => x.id === 'starred_api');
            const ids = (f?.accounts || []).map(x => x.id);
            if (!ids.length) return;
            await api('/admin/accounts/batch', {
              method: 'POST',
              body: JSON.stringify({ ids, action: 'set_allow_api', allow_api: false }),
            });
            toast(`✓ 已将 ${ids.length} 个收藏主力号设为仅手工自用`, 'ok');
            closeFn();
            Accounts.load();
          };
        }
        ov.querySelectorAll('[data-fix-proxy]').forEach(btn => {
          btn.onclick = () => {
            const ids = (btn.dataset.fixProxy || '').split(',').filter(Boolean);
            closeFn();
            Accounts.batchMode = true;
            Accounts.selectedIds = new Set(ids);
            Accounts.render();
            Accounts.batchAssignProxies();
          };
        });
      },
    });
  },

  async syncBrowser(id) {
    try {
      const r = await api(`/admin/accounts/${id}/browser/sync`, { method: 'POST' });
      toast('✓ ' + (r.message || '已同步'), 'ok');
      reloadActiveViews();
    } catch (e) {
      toast('同步失败：' + e.message, 'bad');
    }
  },

  async closeBrowser(id) {
    try {
      const r = await api(`/admin/accounts/${id}/browser/close`, { method: 'POST' });
      toast(r.synced ? '✓ 已同步 Cookie 并关闭窗口' : '已关闭浏览器窗口', 'ok');
      reloadActiveViews();
    } catch (e) {
      toast('关闭失败：' + e.message, 'bad');
    }
  },

  reloginQuick(id) {
    const acc = State.accounts.find(a => a.id === id) || {};
    QuickLogin.open({
      accountId: id,
      label: acc.label || '',
      remark: acc.remark || '',
      color: acc.color || '',
    });
  },

  async sessionCheck(id) {
    toast('正在轻量检查 /api/session…');
    try {
      const r = await api(`/admin/accounts/${id}/session-check?wake_vm=false`, { method: 'POST' });
      toast((r.ok ? '✓ ' : '⚠️ ') + (r.message || '完成'), r.ok ? 'ok' : 'warn');
      reloadActiveViews();
    } catch (e) {
      toast('检测失败：' + e.message, 'bad');
    }
  },

  async refreshAll() {
    toast('正在批量查询全部启用账号额度…', 'warn');
    try {
      const r = await api('/admin/quota/refresh-all', { method: 'POST' });
      toast(`✓ ${r.message}`, r.fail_count ? 'warn' : 'ok');
    } catch (e) {
      toast('刷新失败：' + e.message, 'bad');
    }
    this.load();
  },

  async closeAllBrowsers() {
    try {
      const r = await api('/admin/browsers/close-all', { method: 'POST' });
      toast(`✓ 已关闭 ${r.closed} 个独立窗口（自动同步 ${r.synced} 个 Cookie）`, 'ok');
      reloadActiveViews();
    } catch (e) {
      toast('操作失败：' + e.message, 'bad');
    }
  },

  async openEnvironment(id) {
    const acc = State.accounts.find(a => a.id === id) || {};
    let env;
    try {
      env = await api(`/admin/accounts/${id}/environment`);
    } catch (e) {
      return toast('读取独立环境信息失败：' + e.message, 'bad');
    }
    const fp = env.fingerprint || {};
    const ps = env.proxy_status || {};
    const iso = acc.isolation || {};
    const isoTip = iso.level === 'high'
      ? '✓ 已具备强防关联隔离：独立物理 Profile 目录 + 专属设备指纹 + 独立出口代理 + WebRTC 防泄露。'
      : iso.level === 'warn'
        ? `⚠️ 防关联提醒：${iso.label}。建议为每个账号配置独立不同节点代理，避免多号共用同一出口 IP。`
        : '🔒 本地存储与浏览器指纹已完全独立；如需跨号网络隔离（防同 IP 关联），建议绑定独立代理节点。';

    openModal({
      title: `独立防关联浏览器环境：${env.email || env.label}`,
      wide: true,
      body: `
        <div class="hint mb-3">${esc(isoTip)}</div>
        <div class="preview-item">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap">
            <div>
              <div style="font-weight:700;font-size:13.5px">隔离身份与运行状态</div>
              <div class="text-muted mono" style="font-size:11px;margin-top:2px">${esc(env.profile_dir)}</div>
            </div>
            <div style="display:flex;gap:6px;flex-wrap:wrap">
              <span class="badge ${env.is_open ? 'ok' : 'mute'}">${env.is_open ? `运行中 (PID ${env.pid})` : '未启动'}</span>
              <span class="badge info">本地缓存 ${esc(fmtBytes(env.profile_size_bytes || 0))}</span>
            </div>
          </div>
          <div class="env-spec-grid">
            <div class="env-spec-item"><div class="env-spec-label">专属指纹 ID</div><div class="env-spec-val">${esc(fp.fp_id || '—')}</div></div>
            <div class="env-spec-item"><div class="env-spec-label">时区 / 语言（按节点匹配）</div><div class="env-spec-val">${esc(fp.timezone || '—')} · ${esc(fp.locale || '—')}</div></div>
            <div class="env-spec-item"><div class="env-spec-label">分辨率 / 窗口尺寸</div><div class="env-spec-val">${fp.screen_width || '—'}×${fp.screen_height || '—'} (窗 ${fp.window_width || '—'}×${fp.window_height || '—'})</div></div>
            <div class="env-spec-item"><div class="env-spec-label">硬件隔离（CPU / 内存）</div><div class="env-spec-val">${fp.hardware_concurrency || '—'} 核 · ${fp.device_memory || '—'} GB · 防 WebRTC 泄露</div></div>
            <div class="env-spec-item" style="grid-column:1/-1"><div class="env-spec-label">WebGL 渲染器伪装</div><div class="env-spec-val" style="font-size:11.5px">${esc(fp.webgl_renderer || '—')}</div></div>
            <div class="env-spec-item" style="grid-column:1/-1">
              <div class="env-spec-label">独立网络代理与出口校验</div>
              <div class="env-spec-val" style="font-size:12px">
                ${env.proxy && env.proxy.server ? esc(env.proxy.server) : '未绑定独立代理（走本机默认网络）'}
                ${ps.exit_ip ? ` · 出口 IP ${esc(ps.exit_ip)}${ps.exit_country ? ` (${esc(ps.exit_country)})` : ''}` : ''}
              </div>
            </div>
            <div class="env-spec-item" style="grid-column:1/-1">
              <div class="env-spec-label">账号分层与防封状态</div>
              <div class="env-spec-val" style="font-size:12px;display:flex;gap:8px;flex-wrap:wrap;align-items:center">
                <span class="badge ${env.allow_api === false ? 'info' : 'ok'}">${env.allow_api === false ? '🛡 仅手工自用（API 隔离）' : '⚡ 允许参与 API 调度'}</span>
                ${env.warmup_active ? `<span class="badge warn">🌱 养号观察期（剩 ${env.warmup_hours_left}h）</span>` : ''}
                ${env.cooldown_active ? `<span class="badge bad">🧊 熔断冷却中（剩 ${env.cooldown_minutes_left}m）</span>` : ''}
              </div>
            </div>
          </div>
          ${(env.events && env.events.length) ? `
            <div style="margin-top:12px">
              <div class="env-spec-label">最近操作与风控事件溯源（最近 ${env.events.length} 条）</div>
              <div class="event-timeline">
                ${env.events.map(ev => `
                  <div class="event-row">
                    <span>${esc(ev.text)}</span>
                    <span class="mono text-muted" style="flex-shrink:0">${fmtTime(ev.ts)}</span>
                  </div>`).join('')}
              </div>
            </div>` : ''}
        </div>`,
      footer: `
        <button class="btn-danger" data-reset>清空缓存并换新指纹</button>
        <button class="btn-ghost" data-allowapi>${env.allow_api === false ? '允许参与 API' : '设为仅手工自用'}</button>
        ${env.cooldown_active ? `<button class="btn-ghost" data-clearcd>解除冷却</button>` : ''}
        <button class="btn-ghost" data-regen>换新指纹</button>
        <button class="btn-ghost" data-proxy>独立代理</button>
        <button class="btn-ghost" data-cancel>关闭</button>
        <button class="btn-primary" data-open>${env.is_open ? '切到独立窗口' : (acc.pending ? '独立窗口去登录' : '打开独立浏览器')}</button>`,
      onMount(ov, closeFn) {
        ov.querySelector('[data-cancel]').onclick = closeFn;
        ov.querySelector('[data-proxy]').onclick = () => { closeFn(); Accounts.openProxy(id); };
        ov.querySelector('[data-allowapi]').onclick = async () => { closeFn(); await Accounts.toggleAllowApi(id); };
        const ccd = ov.querySelector('[data-clearcd]');
        if (ccd) ccd.onclick = async () => { closeFn(); await Accounts.clearCooldown(id); };
        ov.querySelector('[data-open]').onclick = () => {
          closeFn();
          if (acc.pending && !env.is_open) Accounts.reloginQuick(id);
          else Accounts.openBrowser(id);
        };
        ov.querySelector('[data-regen]').onclick = async () => {
          try {
            const r = await api(`/admin/accounts/${id}/fingerprint/regenerate`, {
              method: 'POST',
              body: JSON.stringify({}),
            });
            toast('✓ ' + (r.message || '已更换新指纹'), 'ok');
            closeFn();
            reloadActiveViews();
          } catch (e) {
            toast('更换失败：' + e.message, 'bad');
          }
        };
        ov.querySelector('[data-reset]').onclick = async () => {
          if (!await confirmDialog('确定关闭该账号窗口、彻底清空其独立 Chrome 本地缓存目录并更换一套全新设备指纹？（账号密码/Cookie 记录仍保留）', { danger: true, title: '重置独立浏览器环境' })) return;
          try {
            const r = await api(`/admin/accounts/${id}/environment/reset`, {
              method: 'POST',
              body: JSON.stringify({ regenerate_fp: true, clear_cookies: false }),
            });
            toast('✓ ' + (r.message || '独立环境已重置'), 'ok');
            closeFn();
            reloadActiveViews();
          } catch (e) {
            toast('重置失败：' + e.message, 'bad');
          }
        };
      },
    });
  },

  _collectExistingProxies(excludeAccountId = null) {
    const map = new Map();
    for (const a of (State.accounts || [])) {
      const p = a.proxy || {};
      const srv = (p.server || '').trim();
      if (!srv) continue;
      const key = `${srv.toLowerCase()}|${p.username || ''}|${p.use_front_proxy ? '1' : '0'}`;
      if (!map.has(key)) {
        const ps = a.proxy_status || {};
        map.set(key, {
          server: srv,
          username: p.username || '',
          has_password: Boolean(p.has_password),
          use_front_proxy: Boolean(p.use_front_proxy),
          source_account_id: a.id,
          count: 1,
          exit_country: ps.exit_country || '',
          exit_ip: ps.exit_ip || '',
          sample_label: a.email || a.label || a.id,
        });
      } else {
        const item = map.get(key);
        item.count += 1;
        if (excludeAccountId && item.source_account_id === excludeAccountId && a.id !== excludeAccountId) {
          item.source_account_id = a.id;
        }
      }
    }
    return Array.from(map.values()).sort((x, y) => y.count - x.count);
  },

  openSharedProxyModal(initialIds = null, initialSourceAccountId = null, initialProxyObj = null) {
    const allAccounts = State.accounts || [];
    if (!allAccounts.length) return toast('账号库为空，请先添加账号', 'warn');

    const chosen = new Set(
      Array.isArray(initialIds) && initialIds.length
        ? initialIds
        : Array.from(this.selectedIds || [])
    );
    const presets = this._collectExistingProxies();
    let activeSourceId = initialSourceAccountId || '';
    let lastTestedStatus = null;

    const initServer = (initialProxyObj && initialProxyObj.server)
      || (activeSourceId ? ((allAccounts.find(a => a.id === activeSourceId)?.proxy) || {}).server || '' : '');
    const initUser = (initialProxyObj && initialProxyObj.username)
      || (activeSourceId ? ((allAccounts.find(a => a.id === activeSourceId)?.proxy) || {}).username || '' : '');
    const initHasPass = Boolean(
      activeSourceId && ((allAccounts.find(a => a.id === activeSourceId)?.proxy) || {}).has_password
    );

    const presetHtml = presets.length
      ? `<div class="preview-item mb-3">
          <div style="font-size:12px;font-weight:700;margin-bottom:6px">♻️ 一键复用已有账号的独立代理（自动继承已保存密码）</div>
          <div style="display:flex;gap:6px;flex-wrap:wrap" id="spPresetList">
            ${presets.map(pr => `
              <button type="button" class="${activeSourceId === pr.source_account_id ? 'btn-primary' : 'btn-ghost'} btn-xs sp-preset-btn"
                data-src="${esc(pr.source_account_id)}" data-srv="${esc(pr.server)}" data-usr="${esc(pr.username)}" data-haspw="${pr.has_password ? '1' : '0'}">
                🌐 ${esc(pr.server)}${pr.exit_country ? ` [${esc(pr.exit_country)}]` : ''} · ${pr.count}号在用
              </button>`).join('')}
          </div>
        </div>`
      : '';

    openModal({
      title: '多账号共用同一个独立代理',
      wide: true,
      body: `
        <div class="hint mb-3">
          可勾选任意多个账号统一绑定到<b>同一条独立代理节点</b>（支持 <code>socks5://user:pass@host:port</code>、<code>http://user:pass@host:port</code> 或复用已有节点）。这些账号的自动登录、独立浏览器窗口、查额度与 API 请求都会统一走此代理。
        </div>
        ${presetHtml}
        <div class="form-group mb-2">
          <label>独立代理地址（支持直接粘贴含账密的完整 URL）</label>
          <input type="text" id="spServer" value="${esc(initServer)}" placeholder="socks5://user:pass@host:1080 或 http://127.0.0.1:7897">
        </div>
        <div class="form-row mb-2">
          <div class="form-group">
            <label>用户名（可选，粘贴完整 URL 时可留空）</label>
            <input type="text" id="spUser" value="${esc(initUser)}" autocomplete="off">
          </div>
          <div class="form-group">
            <label>密码（可选）</label>
            <input type="password" id="spPass" placeholder="${initHasPass ? '••••••（已从复用节点继承密码）' : ''}" autocomplete="new-password">
          </div>
        </div>
        <div id="spTestRes" class="hint mb-3">填写或选择代理后，可先点下方「测试连通性」核验出口 IP 与国家，再一键下发。</div>
        <div id="spRiskWarn" class="audit-finding high mb-3" style="display:${chosen.size > 5 ? 'block' : 'none'};margin-top:0">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
            <div style="font-weight:700;font-size:12px">⚠️ 同代理高密度风控提醒（当前已选 <span id="spRiskCnt">${chosen.size}</span> 个账号）</div>
            <button type="button" class="btn-ghost btn-xs" id="spOpenGuideBtn">📖 查看 Muse 封号原因手册</button>
          </div>
          <div class="text-muted" style="font-size:12px;margin-top:4px;line-height:1.55">
            提前分配代理本身不触发风控，但同一出口 IP <b>严禁一口气批量登录或同时活跃超过 3～5 个号</b>（极易触发成批自拍视频验证与连坐封号）。请务必<b>分批错峰登录（单日 ≤ 3～5 个）</b>，并在使用中控制同时活跃数；高价值主力号建议使用独享住宅 IP。
          </div>
        </div>

        <div class="preview-item">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:8px">
            <div style="font-size:13px;font-weight:700">选择要使用此独立代理的账号（已选 <span id="spSelCnt">${chosen.size}</span> / ${allAccounts.length}）</div>
            <div style="display:flex;gap:5px;flex-wrap:wrap">
              <button type="button" class="btn-ghost btn-xs" id="spPickAll">全选当前</button>
              <button type="button" class="btn-ghost btn-xs" id="spPickPending">仅待登录</button>
              <button type="button" class="btn-ghost btn-xs" id="spPickNoProxy">仅未绑代理</button>
              <button type="button" class="btn-ghost btn-xs" id="spPickNone">清空</button>
            </div>
          </div>
          <input type="text" id="spSearch" placeholder="按邮箱、备注、地区（如 JP）或当前代理筛选账号…" style="margin-bottom:8px">
          <div id="spAccList" style="max-height:240px;overflow:auto;display:flex;flex-direction:column;gap:4px"></div>
        </div>`,
      footer: `
        <button class="btn-danger" data-clear-all title="清除已勾选账号的独立代理配置">批量移除代理</button>
        <button class="btn-ghost" data-test>测试连通性</button>
        <button class="btn-ghost" data-cancel>取消</button>
        <button class="btn-primary" data-apply>应用到已选 (<span id="spBtnCnt">${chosen.size}</span>) 个账号</button>`,
      onMount(ov, closeFn) {
        const srvEl = ov.querySelector('#spServer');
        const usrEl = ov.querySelector('#spUser');
        const pwdEl = ov.querySelector('#spPass');
        const resBox = ov.querySelector('#spTestRes');
        const searchEl = ov.querySelector('#spSearch');
        const listEl = ov.querySelector('#spAccList');
        const selCntEl = ov.querySelector('#spSelCnt');
        const btnCntEl = ov.querySelector('#spBtnCnt');
        const riskWarnEl = ov.querySelector('#spRiskWarn');
        const riskCntEl = ov.querySelector('#spRiskCnt');
        const guideBtn = ov.querySelector('#spOpenGuideBtn');
        if (guideBtn) {
          guideBtn.onclick = () => {
            closeFn();
            Accounts.openAntiBanGuide();
          };
        }

        const markCustom = () => {
          activeSourceId = '';
          lastTestedStatus = null;
          ov.querySelectorAll('.sp-preset-btn').forEach(b => {
            b.classList.remove('btn-primary');
            b.classList.add('btn-ghost');
          });
          if (pwdEl && pwdEl.placeholder.includes('继承')) pwdEl.placeholder = '';
        };
        srvEl.addEventListener('input', markCustom);
        usrEl.addEventListener('input', markCustom);
        pwdEl.addEventListener('input', markCustom);

        ov.querySelectorAll('.sp-preset-btn').forEach(btn => {
          btn.onclick = () => {
            activeSourceId = btn.dataset.src || '';
            srvEl.value = btn.dataset.srv || '';
            usrEl.value = btn.dataset.usr || '';
            pwdEl.value = '';
            pwdEl.placeholder = btn.dataset.haspw === '1' ? '••••••（将自动继承已保存密码）' : '';
            lastTestedStatus = null;
            ov.querySelectorAll('.sp-preset-btn').forEach(b => {
              const on = b === btn;
              b.classList.toggle('btn-primary', on);
              b.classList.toggle('btn-ghost', !on);
            });
            resBox.textContent = `已选择复用代理 ${srvEl.value}（密码将由后端安全继承）。`;
          };
        });

        const getVisible = () => {
          const q = (searchEl.value || '').trim().toLowerCase();
          return allAccounts.filter(a => {
            if (!q) return true;
            const hay = [a.email, a.label, a.remark, a.region_hint, (a.proxy || {}).server, ...(a.tags || [])].join(' ').toLowerCase();
            return hay.includes(q);
          });
        };

        const syncCounts = () => {
          if (selCntEl) selCntEl.textContent = chosen.size;
          if (btnCntEl) btnCntEl.textContent = chosen.size;
          if (riskCntEl) riskCntEl.textContent = chosen.size;
          if (riskWarnEl) riskWarnEl.style.display = chosen.size > 5 ? 'block' : 'none';
        };

        const renderList = () => {
          const vis = getVisible();
          if (!vis.length) {
            listEl.innerHTML = '<div class="text-muted" style="padding:12px;text-align:center;font-size:12px">没有匹配的账号</div>';
            syncCounts();
            return;
          }
          listEl.innerHTML = vis.map(a => {
            const checked = chosen.has(a.id);
            const curSrv = (a.proxy || {}).server || '';
            return `<label style="display:flex;align-items:center;justify-content:space-between;gap:8px;padding:6px 8px;border-radius:8px;cursor:pointer;border:1px solid var(--border);background:${checked ? 'rgba(99,102,241,.08)' : 'transparent'}">
              <div style="display:flex;align-items:center;gap:8px;min-width:0">
                <input type="checkbox" data-aid="${esc(a.id)}" ${checked ? 'checked' : ''} style="width:15px;height:15px;flex-shrink:0">
                <span class="mono" style="font-size:12px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(a.email || a.label || a.id)}</span>
                ${a.region_hint ? `<span class="badge warn" style="font-size:10px">${esc(a.region_hint)}</span>` : ''}
                ${a.pending ? '<span class="badge mute" style="font-size:10px">待登录</span>' : '<span class="badge ok" style="font-size:10px">已登录</span>'}
              </div>
              <span class="text-muted mono" style="font-size:11px;flex-shrink:0">${curSrv ? esc(curSrv) : '直连'}</span>
            </label>`;
          }).join('');
          listEl.querySelectorAll('input[type="checkbox"][data-aid]').forEach(cb => {
            cb.onchange = () => {
              const aid = cb.dataset.aid;
              if (cb.checked) chosen.add(aid);
              else chosen.delete(aid);
              cb.closest('label').style.background = cb.checked ? 'rgba(99,102,241,.08)' : 'transparent';
              syncCounts();
            };
          });
          syncCounts();
        };

        searchEl.oninput = renderList;
        ov.querySelector('#spPickAll').onclick = () => { getVisible().forEach(a => chosen.add(a.id)); renderList(); };
        ov.querySelector('#spPickPending').onclick = () => { chosen.clear(); getVisible().filter(a => a.pending).forEach(a => chosen.add(a.id)); renderList(); };
        ov.querySelector('#spPickNoProxy').onclick = () => { chosen.clear(); getVisible().filter(a => !(a.proxy && a.proxy.server)).forEach(a => chosen.add(a.id)); renderList(); };
        ov.querySelector('#spPickNone').onclick = () => { chosen.clear(); renderList(); };
        renderList();

        const buildPayload = () => {
          if (activeSourceId) {
            return { source_account_id: activeSourceId };
          }
          const server = srvEl.value.trim();
          const username = usrEl.value.trim();
          const password = pwdEl.value;
          if (!server) return null;
          const proxy = { server };
          if (username) proxy.username = username;
          if (password !== '') proxy.password = password;
          return { proxy };
        };

        ov.querySelector('[data-cancel]').onclick = closeFn;

        ov.querySelector('[data-test]').onclick = async () => {
          const pl = buildPayload();
          if (!pl) return toast('请先输入代理地址或点击上方已有代理', 'warn');
          resBox.textContent = '正在测试代理出口连通性与归属地区…';
          try {
            const r = await api('/admin/proxy/test', {
              method: 'POST',
              body: JSON.stringify(pl),
            });
            lastTestedStatus = r.proxy_reachable ? r : null;
            resBox.innerHTML = `${r.proxy_reachable ? '✓ 代理可达' : '✗ 代理不可达'}${r.exit_ip ? ` · 出口 IP: <b>${esc(r.exit_ip)}</b>` : ''}${r.exit_country ? ` <span class="badge ok">${esc(r.exit_country)}</span>` : ''}<br>${esc(r.message || '')}`;
            toast(r.ok ? '✓ 代理检测通过' : '代理检测未通过', r.ok ? 'ok' : 'warn');
          } catch (e) {
            lastTestedStatus = null;
            resBox.textContent = '测试出错：' + e.message;
            toast('测试失败：' + e.message, 'bad');
          }
        };

        ov.querySelector('[data-apply]').onclick = async () => {
          const ids = Array.from(chosen);
          if (!ids.length) return toast('请至少勾选 1 个账号', 'warn');
          const pl = buildPayload();
          if (!pl) return toast('请先输入一条独立代理地址或点选已有代理', 'warn');
          try {
            const body = { ids, action: 'assign_shared_proxy', ...pl };
            if (lastTestedStatus) body.proxy_status = lastTestedStatus;
            const r = await api('/admin/accounts/batch', {
              method: 'POST',
              body: JSON.stringify(body),
            });
            const skipTip = (r.skipped_busy && r.skipped_busy.length) ? `（另有 ${r.skipped_busy.length} 个忙碌中已跳过）` : '';
            toast(`✓ 已为 ${r.affected} 个账号绑定同一个独立代理${skipTip}`, 'ok');
            closeFn();
            reloadActiveViews();
          } catch (e) {
            toast('绑定失败：' + e.message, 'bad');
          }
        };

        ov.querySelector('[data-clear-all]').onclick = async () => {
          const ids = Array.from(chosen);
          if (!ids.length) return toast('请先勾选要移除代理的账号', 'warn');
          if (!await confirmDialog(`确定移除已选 ${ids.length} 个账号的独立代理配置并恢复默认网络？`, { danger: true, title: '批量移除独立代理' })) return;
          try {
            const r = await api('/admin/accounts/batch', {
              method: 'POST',
              body: JSON.stringify({ ids, action: 'clear_proxy' }),
            });
            toast(`✓ 已移除 ${r.affected} 个账号的独立代理`, 'ok');
            closeFn();
            reloadActiveViews();
          } catch (e) {
            toast('操作失败：' + e.message, 'bad');
          }
        };
      },
    });
  },

  batchAssignProxies() {
    const ids = Array.from(this.selectedIds);
    if (!ids.length) return toast('请先勾选账号', 'warn');
    openModal({
      title: `批量 1 对 1 绑定独立代理（已选 ${ids.length} 个账号）`,
      wide: true,
      body: `
        <div class="hint mb-3">
          每行粘贴 1 条代理链接（支持 <code>socks5://user:pass@host:port</code> 或 <code>http://host:port</code>），将按顺序 <b>1 对 1</b> 分配给选中的 ${ids.length} 个账号，实现独立出口 IP 防关联。
        </div>
        <div class="preview-item mb-3">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap">
            <div style="font-size:12px"><b>⚡ 零成本 Clash / Mihomo 本地多端口分流生成：</b></div>
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
              <select id="bpProto" style="width:92px;padding:4px 6px;font-size:12px">
                <option value="socks5">socks5</option>
                <option value="http">http</option>
              </select>
              <input type="number" id="bpStartPort" value="1081" min="1024" max="65000" style="width:90px;padding:4px 8px;font-size:12px" title="起始本地端口">
              <button type="button" class="btn-ghost btn-xs" id="bpGenLocal">生成 ${ids.length} 个连续端口</button>
              <button type="button" class="btn-ghost btn-xs" id="bpCopyClash">复制 Clash YAML</button>
            </div>
          </div>
        </div>
        <textarea id="bpLines" class="paste-area" style="min-height:170px" placeholder="socks5://user:pass@jp1.example.com:1080\nsocks5://user:pass@jp2.example.com:1080"></textarea>
        <div id="bpCountHint" class="text-muted mt-2" style="font-size:12px">已输入 0 条 / 选中 ${ids.length} 个账号</div>`,
      footer: '<button class="btn-ghost" data-cancel>取消</button><button class="btn-primary" data-ok>一键 1对1 绑定</button>',
      onMount(ov, closeFn) {
        const ta = ov.querySelector('#bpLines');
        const hint = ov.querySelector('#bpCountHint');
        const updateCnt = () => {
          const lines = ta.value.split(/\r?\n/).map(s => s.trim()).filter(Boolean);
          hint.textContent = `已输入 ${lines.length} 条代理 / 选中 ${ids.length} 个账号（本次将绑定前 ${Math.min(lines.length, ids.length)} 个）`;
        };
        ta.oninput = updateCnt;
        ov.querySelector('#bpGenLocal').onclick = () => {
          const proto = ov.querySelector('#bpProto').value || 'socks5';
          const start = parseInt(ov.querySelector('#bpStartPort').value, 10) || 1081;
          const gen = ids.map((_, i) => `${proto}://127.0.0.1:${start + i}`);
          ta.value = gen.join('\n');
          updateCnt();
          toast(`✓ 已生成 ${gen.length} 条本地分流端口，确认后即可一键绑定`, 'ok');
        };
        ov.querySelector('#bpCopyClash').onclick = () => {
          const start = parseInt(ov.querySelector('#bpStartPort').value, 10) || 1081;
          const yaml = 'listeners:\n' + ids.map((_, i) =>
            `  - name: muse-${i + 1}\n    type: mixed\n    port: ${start + i}\n    listen: 127.0.0.1\n    proxy: 请替换为节点${i + 1}名称`
          ).join('\n');
          Accounts.copyText(yaml, 'Clash/Mihomo 多端口 listeners 配置已复制');
        };
        ov.querySelector('[data-cancel]').onclick = closeFn;
        ov.querySelector('[data-ok]').onclick = async () => {
          const proxies = ta.value.split(/\r?\n/).map(s => s.trim()).filter(Boolean);
          if (!proxies.length) return toast('请至少粘贴 1 条代理链接', 'warn');
          try {
            const r = await api('/admin/accounts/batch', {
              method: 'POST',
              body: JSON.stringify({ ids, action: 'assign_proxies', proxies }),
            });
            toast(`✓ 已为 ${r.affected} 个账号完成 1 对 1 独立代理绑定`, 'ok');
            closeFn();
            Accounts.load();
          } catch (e) {
            toast('绑定失败：' + e.message, 'bad');
          }
        };
        setTimeout(() => ta.focus(), 100);
      },
    });
  },

  async quota(id) {
    if (this.quotaLoadingIds.has(id)) return;
    this.quotaLoadingIds.add(id);
    this.render();
    toast('正在独立隔离环境中读取最新额度…');
    try {
      const q = await api(`/admin/accounts/${id}/quota`, { method: 'POST' });
      if (q.found) {
        const extra = q.extra_left_text || q.extra_left ? ` · 额外 ${q.extra_left_text || q.extra_left}` : '';
        toast(`✓ 额度：${q.plan || '已读取'} · 本周剩 ${q.weekly_remaining_pct ?? '?'}%${extra}`, 'ok');
      } else {
        toast('未读到额度数据', 'warn');
      }
      await reloadActiveViews();
    } catch (e) {
      toast('查询失败：' + e.message, 'bad');
    } finally {
      this.quotaLoadingIds.delete(id);
      this.render();
    }
  },

  async invite(id) {
    toast('正在读取邀请余额…');
    try {
      const r = await api(`/admin/accounts/${id}/invite`, { method: 'POST' });
      if (r.found) {
        const bits = [];
        if (r.credit_amount != null) bits.push('$' + r.credit_amount);
        if (r.credit_count != null) bits.push(r.credit_count + ' 积分');
        if (r.invited_count != null) bits.push('已邀 ' + r.invited_count + ' 人');
        toast('邀请余额：' + (bits.join('，') || '已读取'), 'ok');
      } else {
        toast(r.reason || '没读到邀请余额', 'warn');
      }
      reloadActiveViews();
    } catch (e) {
      toast('读取失败：' + e.message, 'bad');
    }
  },

  openProxy(id) {
    const acc = State.accounts.find(a => a.id === id) || {};
    const cur = acc.proxy || {};
    const ps = acc.proxy_status || {};
    const presets = this._collectExistingProxies(id).filter(pr => pr.source_account_id !== id);
    let reuseSourceId = '';
    const presetHtml = presets.length
      ? `<div class="preview-item mb-3">
          <div style="font-size:12px;font-weight:700;margin-bottom:6px">♻️ 快速复用其他账号的独立代理（自动继承密码）</div>
          <div style="display:flex;gap:6px;flex-wrap:wrap">
            ${presets.map(pr => `
              <button type="button" class="btn-ghost btn-xs px-reuse-btn"
                data-src="${esc(pr.source_account_id)}" data-srv="${esc(pr.server)}" data-usr="${esc(pr.username)}" data-haspw="${pr.has_password ? '1' : '0'}" data-front="${pr.use_front_proxy ? '1' : '0'}">
                🌐 ${esc(pr.server)}${pr.use_front_proxy ? ' [二级中转]' : ''}${pr.exit_country ? ` [${esc(pr.exit_country)}]` : ''} · ${pr.count}号在用
              </button>`).join('')}
          </div>
        </div>`
      : '';
    openModal({
      title: `独立代理设置：${acc.label || id}`,
      wide: true,
      body: `
        <div class="hint mb-3">
          支持 HTTP 与 SOCKS5 / SOCKS5h（支持直接粘贴含账密的完整代理链接）。用户名/密码支持 <code>{account}</code> 动态会话模板（例如 Resin 代理填 <code>user-session-{account}</code>，自动按账号 ID 绑定独立粘性出口 IP）。失败绝不回退直连。
        </div>
        ${presetHtml}
        <div class="form-group mb-3">
          <label>代理地址（可直接粘贴完整 URL）</label>
          <input type="text" id="pxServer" value="${esc(cur.server || '')}" placeholder="socks5://user-session-{account}:pass@host:1080 或 http://host:8080">
        </div>
        <div class="form-row">
          <div class="form-group">
            <label>用户名（可选，支持 {account} 模板）</label>
            <input type="text" id="pxUser" value="${esc(cur.username || '')}" autocomplete="off">
          </div>
          <div class="form-group">
            <label>密码（留空且地址/用户名不变时保留原密码）</label>
            <input type="password" id="pxPass" placeholder="${cur.has_password ? '••••••（已保存）' : ''}" autocomplete="new-password">
          </div>
        </div>
        <div class="form-group mt-2">
          <label style="display:flex;align-items:center;gap:8px;cursor:pointer;margin:0">
            <input type="checkbox" id="pxUseFront" style="width:auto" ${cur.use_front_proxy ? 'checked' : ''}>
            <span>经「设置 → 全局前置中转代理」二级链式转发（前置 → 本落地代理）</span>
          </label>
        </div>
        <div id="pxResult" class="mt-3 hint">${ps.checked_at ? `上次检测：${ps.proxy_reachable ? '✓ 已连通' : '✗ 未通过'}${ps.exit_ip ? ' · 出口 IP ' + esc(ps.exit_ip) : ''} · ${esc(ps.message || '')}` : '当前尚未测试连通性'}</div>`,
      footer: `
        <button class="btn-danger" data-clear ${cur.server ? '' : 'hidden'}>移除代理</button>
        <button class="btn-ghost" data-share-multi title="将此独立代理同时应用到多个账号">🌐 多号共用…</button>
        <button class="btn-ghost" data-test>测试连通性</button>
        <button class="btn-ghost" data-cancel>取消</button>
        <button class="btn-primary" data-save>保存代理</button>`,
      onMount(ov, closeFn) {
        const srvEl = ov.querySelector('#pxServer');
        const usrEl = ov.querySelector('#pxUser');
        const pwdEl = ov.querySelector('#pxPass');
        const frontEl = ov.querySelector('#pxUseFront');
        const clearReuse = () => {
          reuseSourceId = '';
          ov.querySelectorAll('.px-reuse-btn').forEach(b => {
            b.classList.remove('btn-primary');
            b.classList.add('btn-ghost');
          });
        };
        srvEl.addEventListener('input', clearReuse);
        usrEl.addEventListener('input', clearReuse);
        pwdEl.addEventListener('input', clearReuse);
        if (frontEl) frontEl.addEventListener('change', clearReuse);

        ov.querySelectorAll('.px-reuse-btn').forEach(btn => {
          btn.onclick = () => {
            reuseSourceId = btn.dataset.src || '';
            srvEl.value = btn.dataset.srv || '';
            usrEl.value = btn.dataset.usr || '';
            pwdEl.value = '';
            pwdEl.placeholder = btn.dataset.haspw === '1' ? '••••••（将自动继承已保存密码）' : '';
            ov.querySelectorAll('.px-reuse-btn').forEach(b => {
              const on = b === btn;
              b.classList.toggle('btn-primary', on);
              b.classList.toggle('btn-ghost', !on);
            });
          };
        });

        const buildProxyObj = () => {
          const server = srvEl.value.trim();
          const username = usrEl.value.trim();
          const password = pwdEl.value;
          const use_front_proxy = Boolean(frontEl && frontEl.checked);
          if (!server) return null;
          const obj = { server, use_front_proxy };
          if (username) obj.username = username;
          if (password !== '') obj.password = password;
          return obj;
        };
        const resBox = ov.querySelector('#pxResult');
        ov.querySelector('[data-cancel]').onclick = closeFn;
        ov.querySelector('[data-share-multi]').onclick = () => {
          const p = buildProxyObj();
          const srcId = reuseSourceId || (cur.server && p && p.server === cur.server && (p.username || '') === (cur.username || '') && !p.password ? id : null);
          closeFn();
          Accounts.openSharedProxyModal([id], srcId, srcId ? null : p);
        };
        ov.querySelector('[data-test]').onclick = async () => {
          if (reuseSourceId) {
            resBox.textContent = '正在测试所选复用代理的出口 IP 与连通性…';
            try {
              const r = await api('/admin/proxy/test', {
                method: 'POST',
                body: JSON.stringify({ source_account_id: reuseSourceId }),
              });
              resBox.innerHTML = `${r.proxy_reachable ? '✓ 代理可达' : '✗ 代理不可达'}${r.exit_ip ? ` · 出口 IP: <b>${esc(r.exit_ip)}</b>` : ''}${r.exit_country ? ` <span class="badge ok">${esc(r.exit_country)}</span>` : ''}<br>${esc(r.message || '')}`;
              toast(r.ok ? '✓ 代理检测通过' : '代理检测未通过', r.ok ? 'ok' : 'warn');
            } catch (e) {
              resBox.textContent = '测试出错：' + e.message;
              toast('测试失败：' + e.message, 'bad');
            }
            return;
          }
          const p = buildProxyObj();
          if (!p && !cur.server) return toast('请先填写代理地址', 'warn');
          resBox.textContent = '正在测试代理出口 IP 与 Muse 会话…';
          try {
            const r = await api(`/admin/accounts/${id}/proxy/test`, {
              method: 'POST',
              body: p ? JSON.stringify({ proxy: p }) : undefined,
            });
            resBox.innerHTML = `${r.proxy_reachable ? '✓ 代理可达' : '✗ 代理不可达'}${r.via_front_proxy ? ' <span class="badge">经前置中转</span>' : ''}${r.exit_ip ? ` · 出口 IP: <b>${esc(r.exit_ip)}</b>` : ''}${r.exit_country ? ` <span class="badge ${r.region_match === false ? 'warn' : 'ok'}">${esc(r.exit_country)}</span>` : ''}${r.session_ok !== null && r.session_ok !== undefined ? ` · 会话: ${r.session_ok ? '有效' : '失败'}` : ''}<br>${esc(r.message || '')}`;
            toast(r.ok ? '✓ 代理检测通过' : '代理检测未通过', r.ok ? 'ok' : 'warn');
            if (r.tested_saved_proxy) reloadActiveViews();
          } catch (e) {
            resBox.textContent = '测试出错：' + e.message;
            toast('测试失败：' + e.message, 'bad');
          }
        };
        ov.querySelector('[data-save]').onclick = async () => {
          if (reuseSourceId) {
            try {
              await api('/admin/accounts/batch', {
                method: 'POST',
                body: JSON.stringify({ ids: [id], action: 'assign_shared_proxy', source_account_id: reuseSourceId }),
              });
              toast('✓ 已复用并绑定该独立代理', 'ok');
              closeFn();
              reloadActiveViews();
            } catch (e) {
              toast('保存失败：' + e.message, 'bad');
            }
            return;
          }
          const p = buildProxyObj();
          if (!p) return toast('请输入代理地址（若要清除请点移除代理）', 'warn');
          try {
            await api(`/admin/accounts/${id}`, {
              method: 'PATCH',
              body: JSON.stringify({ proxy: p }),
            });
            toast('✓ 代理配置已保存', 'ok');
            closeFn();
            reloadActiveViews();
          } catch (e) {
            toast('保存失败：' + e.message, 'bad');
          }
        };
        ov.querySelector('[data-clear]').onclick = async () => {
          try {
            await api(`/admin/accounts/${id}`, {
              method: 'PATCH',
              body: JSON.stringify({ proxy: null }),
            });
            toast('✓ 已移除代理，恢复默认网络', 'ok');
            closeFn();
            reloadActiveViews();
          } catch (e) {
            toast('操作失败：' + e.message, 'bad');
          }
        };
      },
    });
  },

  async openCredentials(id) {
    let cred;
    try {
      cred = await api(`/admin/accounts/${id}/credentials`);
      this.credCache[id] = cred;
    } catch (e) {
      return toast('读取凭证失败：' + e.message, 'bad');
    }

    let totpData = cred.totp || null;
    let timer = null;
    let showPass = false;

    const ltypeLabel = LOGIN_TYPE_LABELS[cred.login_type] || cred.login_type || '待登录';
    openModal({
      title: `登录凭证与接码：${cred.label || id}`,
      wide: true,
      body: `
        <div class="preview-list" style="gap:10px">
          <div class="preview-item">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
              <div>
                <div class="text-muted" style="font-size:11px">登录邮箱</div>
                <div class="mono" style="font-size:14px;font-weight:700">${esc(cred.email || '未填写')}</div>
              </div>
              <div style="display:flex;gap:6px;align-items:center">
                <span class="badge info">${esc(ltypeLabel)}</span>
                ${cred.region_hint ? `<span class="badge warn">${esc(cred.region_hint)}节点</span>` : ''}
                ${cred.email ? `<button class="btn-primary btn-xs" id="credCopyEmail">复制邮箱</button>` : ''}
              </div>
            </div>
          </div>

          ${cred.password ? `
          <div class="preview-item">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
              <div>
                <div class="text-muted" style="font-size:11px">登录密码</div>
                <div class="mono" id="credPassVal" style="font-size:14px;font-weight:700">••••••••••••</div>
              </div>
              <div style="display:flex;gap:6px">
                <button class="btn-ghost btn-xs" id="credTogglePass">显示</button>
                <button class="btn-primary btn-xs" id="credCopyPass">复制密码</button>
              </div>
            </div>
          </div>` : ''}

          ${cred.totp_secret ? `
          <div class="preview-item">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
              <div>
                <div class="text-muted" style="font-size:11px">2FA 动态验证码（本地实时计算）</div>
                <div style="display:flex;align-items:baseline;gap:10px;margin-top:2px">
                  <span class="mono" id="credTotpCode" style="font-size:24px;font-weight:800;letter-spacing:3px;color:var(--primary)">${esc(totpData ? totpData.code : '密钥无效')}</span>
                  <span class="text-muted" id="credTotpLeft" style="font-size:12px">${totpData ? `${totpData.remaining}s 后刷新` : ''}</span>
                </div>
                <div class="mono text-muted" style="font-size:11px;margin-top:4px">密钥：${esc(cred.totp_secret)}</div>
              </div>
              <div style="display:flex;gap:6px;flex-wrap:wrap">
                ${totpData ? `<button class="btn-primary btn-xs" id="credCopyTotp">复制 6 位码</button>` : ''}
                <button class="btn-ghost btn-xs" id="credCopySecret">复制密钥</button>
                ${safeHttpUrl(cred.totp_url) ? `<a class="btn-ghost btn-xs" href="${esc(safeHttpUrl(cred.totp_url))}" target="_blank" rel="noopener noreferrer" style="text-decoration:none;display:inline-flex;align-items:center">备用网址</a>` : ''}
              </div>
            </div>
          </div>` : ''}

          ${cred.verify_url ? `
          <div class="preview-item">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
              <div style="min-width:0;flex:1">
                <div class="text-muted" style="font-size:11px">收验证码 / 接码链接</div>
                <div class="mono" style="font-size:12px;word-break:break-all">${esc(cred.verify_url)}</div>
              </div>
              <div style="display:flex;gap:6px;flex-wrap:wrap">
                <button class="btn-primary btn-xs" id="credFetchOtp">一键收码</button>
                <button class="btn-ghost btn-xs" id="credCopyVerify">复制链接</button>
                ${safeHttpUrl(cred.verify_url) ? `<a class="btn-ghost btn-xs" href="${esc(safeHttpUrl(cred.verify_url))}" target="_blank" rel="noopener noreferrer" style="text-decoration:none;display:inline-flex;align-items:center">浏览器打开 ↗</a>` : ''}
              </div>
            </div>
            <div id="credOtpOut" class="mt-2"></div>
          </div>` : ''}

          ${(cred.login_notes || cred.remark) ? `
          <div class="hint" style="margin:0">
            ${cred.login_notes ? `<div><b>登录要点：</b>${esc(cred.login_notes)}</div>` : ''}
            ${cred.remark ? `<div><b>备注：</b>${esc(cred.remark)}</div>` : ''}
          </div>` : ''}
        </div>`,
      footer: `
        <button class="btn-ghost" data-edit>编辑凭证</button>
        <button class="btn-ghost" data-cancel>关闭</button>
        <button class="btn-primary" data-login>${cred.pending ? '打开 Chrome 去登录' : '重登 / 刷新凭证'}</button>`,
      onMount(ov, closeFn) {
        const stopTimer = () => { if (timer) { clearInterval(timer); timer = null; } };
        const cleanupClose = () => { stopTimer(); closeFn(); };
        ov.querySelector('[data-cancel]').onclick = cleanupClose;
        ov.querySelector('[data-close]').onclick = cleanupClose;
        ov.onclick = (e) => { if (e.target === ov) cleanupClose(); };
        ov.querySelector('[data-edit]').onclick = () => { cleanupClose(); Accounts.editMeta(id); };
        ov.querySelector('[data-login]').onclick = () => { cleanupClose(); Accounts.reloginQuick(id); };

        const copyEmailBtn = ov.querySelector('#credCopyEmail');
        if (copyEmailBtn) copyEmailBtn.onclick = () => Accounts.copyText(cred.email, '邮箱已复制');

        const togglePassBtn = ov.querySelector('#credTogglePass');
        const passValEl = ov.querySelector('#credPassVal');
        if (togglePassBtn && passValEl) {
          togglePassBtn.onclick = () => {
            showPass = !showPass;
            passValEl.textContent = showPass ? cred.password : '••••••••••••';
            togglePassBtn.textContent = showPass ? '隐藏' : '显示';
          };
        }
        const copyPassBtn = ov.querySelector('#credCopyPass');
        if (copyPassBtn) copyPassBtn.onclick = () => Accounts.copyText(cred.password, '密码已复制');
        const copySecretBtn = ov.querySelector('#credCopySecret');
        if (copySecretBtn) copySecretBtn.onclick = () => Accounts.copyText(cred.totp_secret, '2FA 密钥已复制');
        const copyVerifyBtn = ov.querySelector('#credCopyVerify');
        if (copyVerifyBtn) copyVerifyBtn.onclick = () => Accounts.copyText(cred.verify_url, '接码链接已复制');
        const copyTotpBtn = ov.querySelector('#credCopyTotp');
        if (copyTotpBtn) copyTotpBtn.onclick = () => Accounts.copyText(totpData ? totpData.code : '', '6 位验证码已复制');

        const fetchOtpBtn = ov.querySelector('#credFetchOtp');
        const otpOut = ov.querySelector('#credOtpOut');
        if (fetchOtpBtn && otpOut) {
          fetchOtpBtn.onclick = async () => {
            fetchOtpBtn.disabled = true;
            otpOut.innerHTML = '<div class="hint">正在拉取最新验证码…</div>';
            try {
              const r = await api(`/admin/accounts/${id}/fetch-otp`, { method: 'POST' });
              const btns = (r.codes || []).map(c => `<button type="button" class="btn-primary btn-xs mono" onclick="Accounts.copyText(${escJsAttr(c)},${escJsAttr('验证码 ' + c + ' 已复制')})">复制 ${esc(c)}</button>`).join(' ');
              otpOut.innerHTML = `<div class="vault-otp-box"><div>${btns || '<span class="badge warn">未识别出 6 位数字</span>'}</div><div class="mono text-muted" style="font-size:11px;word-break:break-all">${esc(r.preview || '')}</div></div>`;
            } catch (e) {
              otpOut.innerHTML = `<div class="hint" style="color:var(--danger)">拉取失败：${esc(e.message)}</div>`;
            } finally {
              fetchOtpBtn.disabled = false;
            }
          };
        }

        if (cred.totp_secret && totpData) {
          const codeEl = ov.querySelector('#credTotpCode');
          const leftEl = ov.querySelector('#credTotpLeft');
          let fetching = false;
          timer = setInterval(async () => {
            if (!document.body.contains(ov)) return stopTimer();
            totpData.remaining -= 1;
            if (totpData.remaining <= 0 && !fetching) {
              fetching = true;
              try {
                const fresh = await api(`/admin/accounts/${id}/totp`);
                totpData = fresh;
                if (codeEl) codeEl.textContent = fresh.code;
              } catch (e) {
                totpData.remaining = 30;
              } finally {
                fetching = false;
              }
            }
            if (leftEl && totpData) leftEl.textContent = `${Math.max(1, totpData.remaining)}s 后刷新`;
          }, 1000);
        }
      },
    });
  },

  async editMeta(id) {
    const acc = State.accounts.find(a => a.id === id) || {};
    let cred = {};
    try {
      cred = await api(`/admin/accounts/${id}/credentials`);
    } catch (e) {}
    let selectedColor = acc.color || '';
    const curType = cred.login_type || acc.login_type || 'email_otp';
    openModal({
      title: '编辑账号与登录信息',
      wide: true,
      body: `
        <div class="form-row">
          <div class="form-group">
            <label>账号名称</label>
            <input type="text" id="edLabel" value="${esc(acc.label || '')}">
          </div>
          <div class="form-group">
            <label>登录邮箱</label>
            <input type="text" id="edEmail" value="${esc(cred.email || acc.email || '')}" placeholder="user@example.com">
          </div>
        </div>
        <div class="form-row mt-2">
          <div class="form-group">
            <label>登录方式</label>
            <select id="edLoginType">
              <option value="email_otp" ${curType === 'email_otp' ? 'selected' : ''}>邮箱 + 接码链接</option>
              <option value="password_2fa" ${curType === 'password_2fa' ? 'selected' : ''}>邮箱 + 密码 + 2FA</option>
              <option value="password_otp" ${curType === 'password_otp' ? 'selected' : ''}>邮箱 + 密码 + 接码链接</option>
              <option value="password" ${curType === 'password' ? 'selected' : ''}>仅邮箱 + 密码</option>
              <option value="cookie" ${curType === 'cookie' ? 'selected' : ''}>纯 Cookie</option>
            </select>
          </div>
          <div class="form-group">
            <label>建议节点 / 地区</label>
            <input type="text" id="edRegion" value="${esc(cred.region_hint || acc.region_hint || '')}" placeholder="例如：JP / US">
          </div>
        </div>
        <div class="form-group mt-2">
          <label>收验证码 / 接码链接</label>
          <input type="text" id="edVerifyUrl" value="${esc(cred.verify_url || acc.verify_url || '')}" placeholder="https://...">
        </div>
        <div class="form-row mt-2">
          <div class="form-group">
            <label>登录密码</label>
            <input type="text" id="edPassword" value="${esc(cred.password || '')}" placeholder="可选">
          </div>
          <div class="form-group">
            <label>2FA 密钥（Base32）</label>
            <input type="text" id="edTotp" value="${esc(cred.totp_secret || '')}" placeholder="例如 16 位大写字母数字">
          </div>
        </div>
        <div class="form-row mt-2">
          <div class="form-group">
            <label>2FA 取码网址（可选）</label>
            <input type="text" id="edTotpUrl" value="${esc(cred.totp_url || acc.totp_url || '')}" placeholder="https://2fa.live">
          </div>
          <div class="form-group">
            <label>登录要点</label>
            <input type="text" id="edLoginNotes" value="${esc(cred.login_notes || acc.login_notes || '')}" placeholder="例如：选密码登录；遇自拍按提示提交">
          </div>
        </div>
        <div class="form-group mt-2">
          <label>备注说明</label>
          <input type="text" id="edRemark" value="${esc(acc.remark || '')}" placeholder="记录用途、购买批次等">
        </div>
        <div class="form-group mt-2">
          <label>卡片色标</label>
          <div class="color-swatches" id="edSwatches">
            ${ACCOUNT_COLORS.map(c => `<button type="button" class="color-swatch ${c.id === selectedColor ? 'on' : ''}" data-c="${esc(c.id)}" title="${esc(c.label)}" style="background:${c.hex}"></button>`).join('')}
          </div>
        </div>`,
      footer: '<button class="btn-ghost" data-cancel>取消</button><button class="btn-primary" data-ok>保存</button>',
      onMount(ov, closeFn) {
        ov.querySelectorAll('#edSwatches .color-swatch').forEach(btn => {
          btn.onclick = () => {
            selectedColor = btn.dataset.c || '';
            ov.querySelectorAll('#edSwatches .color-swatch').forEach(b => b.classList.toggle('on', b === btn));
          };
        });
        ov.querySelector('[data-cancel]').onclick = closeFn;
        ov.querySelector('[data-ok]').onclick = async () => {
          const label = ov.querySelector('#edLabel').value.trim();
          const email = ov.querySelector('#edEmail').value.trim();
          if (!label && !email) return toast('名称或邮箱不能同时为空', 'warn');
          const body = {
            label: label || email,
            email,
            login_type: ov.querySelector('#edLoginType').value,
            region_hint: ov.querySelector('#edRegion').value.trim(),
            verify_url: ov.querySelector('#edVerifyUrl').value.trim(),
            password: ov.querySelector('#edPassword').value,
            totp_secret: ov.querySelector('#edTotp').value.trim(),
            totp_url: ov.querySelector('#edTotpUrl').value.trim(),
            login_notes: ov.querySelector('#edLoginNotes').value.trim(),
            remark: ov.querySelector('#edRemark').value.trim(),
            color: selectedColor,
          };
          try {
            await api(`/admin/accounts/${id}`, {
              method: 'PATCH',
              body: JSON.stringify(body),
            });
            delete Accounts.credCache[id];
            toast('✓ 已更新', 'ok');
            closeFn();
            reloadActiveViews();
          } catch (e) {
            toast('保存失败：' + e.message, 'bad');
          }
        };
      },
    });
  },

  async toggle(id, enabled) {
    try {
      await api(`/admin/accounts/${id}`, { method: 'PATCH', body: JSON.stringify({ enabled }) });
      toast(enabled ? '已启用' : '已禁用', 'ok');
      this.load();
    } catch (e) {
      toast('操作失败：' + e.message, 'bad');
    }
  },

  updateCookie(id) {
    openModal({
      title: '粘贴更新 Cookie',
      wide: true,
      body: `
        <div class="hint mb-3">粘贴该账号最新的 Cookie（支持请求头 / JSON / Netscape / curl，自动识别）</div>
        <textarea id="cookieInput" class="paste-area" placeholder="hatch_sess=...; hatch_vml=..."></textarea>`,
      footer: '<button class="btn-ghost" data-cancel>取消</button><button class="btn-primary" data-ok>更新</button>',
      onMount(ov, closeFn) {
        ov.querySelector('[data-ok]').onclick = async () => {
          const raw = ov.querySelector('#cookieInput').value.trim();
          if (!raw) return toast('请粘贴 Cookie', 'warn');
          try {
            await api(`/admin/accounts/${id}/cookies`, {
              method: 'POST', body: JSON.stringify({ cookie_header: raw }),
            });
            toast('Cookie 已更新', 'ok');
            closeFn(); Accounts.load();
          } catch (e) { toast('更新失败：' + e.message, 'bad'); }
        };
        ov.querySelector('[data-cancel]').onclick = closeFn;
      },
    });
  },

  async del(id, label) {
    if (!await confirmDialog(`确定删除账号「${label}」？如果窗口已打开将同步关闭。`, { danger: true, title: '删除账号' })) return;
    try {
      await api(`/admin/accounts/${id}`, { method: 'DELETE' });
      notifyDesktopAccountSession('closeAccountSession', id);
      this.selectedIds.delete(id);
      delete this.credCache[id];
      toast('已删除', 'ok');
      reloadActiveViews();
    } catch (e) {
      toast('删除失败：' + e.message, 'bad');
    }
  },
};

document.addEventListener('DOMContentLoaded', () => {
  const filterBar = $('accFilter');
  if (filterBar) {
    filterBar.onclick = (e) => {
      const btn = e.target.closest('button[data-f]');
      if (!btn) return;
      $$('button[data-f]', filterBar).forEach(b => b.classList.toggle('on', b === btn));
      State.filter = btn.dataset.f;
      Accounts.render();
    };
  }

  const viewSeg = $('accViewMode');
  if (viewSeg) {
    viewSeg.onclick = (e) => {
      const btn = e.target.closest('button[data-v]');
      if (!btn) return;
      Accounts.viewMode = btn.dataset.v;
      localStorage.setItem(VIEW_MODE_STORE, Accounts.viewMode);
      Accounts.render();
    };
  }

  const sortSel = $('accSort');
  if (sortSel) {
    sortSel.value = Accounts.sortMode;
    sortSel.onchange = () => {
      Accounts.sortMode = sortSel.value;
      localStorage.setItem(SORT_MODE_STORE, Accounts.sortMode);
      Accounts.render();
    };
  }

  const searchInput = $('accSearch');
  const clearBtn = $('accSearchClear');
  if (searchInput) {
    const onAccSearch = debounce(() => {
      Accounts.searchQuery = searchInput.value;
      Accounts.render();
    }, 120);
    searchInput.oninput = () => {
      if (clearBtn) clearBtn.hidden = !searchInput.value;
      onAccSearch();
    };
  }

  // 按 / 键快速聚焦搜索框，按 L 键切换隐私遮罩
  document.addEventListener('keydown', (e) => {
    if (State.page !== 'accounts') return;
    const tag = (document.activeElement && document.activeElement.tagName) || '';
    if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return;
    if (e.key === '/' && searchInput) {
      e.preventDefault();
      searchInput.focus();
    } else if ((e.key === 'l' || e.key === 'L') && !e.metaKey && !e.ctrlKey && !e.altKey) {
      e.preventDefault();
      Accounts.togglePrivacyMask();
    }
  });

  // 极速入库条：实时解析、Cmd/Ctrl+Enter 入库、拖拽 .txt/.json 文件直入
  const qaInput = $('quickAddInput');
  const qaDock = $('quickAddDock');
  if (qaInput) {
    qaInput.oninput = () => {
      clearTimeout(Accounts.qaTimer);
      Accounts.qaTimer = setTimeout(() => Accounts.runQuickAddPreview(), 240);
    };
    qaInput.onkeydown = (e) => {
      if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') {
        e.preventDefault();
        Accounts.quickAddSubmit();
      }
    };
  }
  if (qaDock && qaInput) {
    qaDock.ondragover = (e) => { e.preventDefault(); qaDock.classList.add('dragover'); };
    qaDock.ondragleave = () => qaDock.classList.remove('dragover');
    qaDock.ondrop = async (e) => {
      e.preventDefault();
      qaDock.classList.remove('dragover');
      const files = Array.from(e.dataTransfer?.files || []);
      if (!files.length) return;
      const chunks = [];
      for (const f of files) {
        try { chunks.push(await f.text()); } catch (err) {}
      }
      if (chunks.length) {
        qaInput.value = chunks.join('\n');
        await Accounts.runQuickAddPreview();
      }
    };
  }

  // 全局快捷粘贴：在账号库页面任意空白处按 Cmd/Ctrl+V 粘贴卡密时自动落入极速入库条
  document.addEventListener('paste', (e) => {
    if (State.page !== 'accounts' || !qaInput) return;
    const tag = (document.activeElement && document.activeElement.tagName) || '';
    if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return;
    if (document.querySelector('.modal-overlay')) return;
    const text = (e.clipboardData && e.clipboardData.getData('text')) || '';
    if (text && text.includes('@') && (text.includes('----') || text.includes('http') || text.includes('密码') || text.includes('2FA') || text.includes('账号'))) {
      e.preventDefault();
      qaInput.value = text.trim();
      qaInput.scrollIntoView({ behavior: 'smooth', block: 'center' });
      Accounts.runQuickAddPreview();
    }
  });
});
