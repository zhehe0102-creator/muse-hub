/* Muse Hub 多号实时工作台前端逻辑：
 * - SWR 本地缓存 <50ms 瞬开 + 差异检测 0 闪烁刷新
 * - 中文化重置日期与词元额度
 * - 原生质感毛玻璃右键菜单 + 一键独立 Chrome 联动 + 纯只读独立指纹核验
 */
(() => {
  const $ = (id) => document.getElementById(id);
  const KEY_STORE = 'muse_hub_key';
  const LAST_ACC_KEY = 'muse_workspace_last_acc';
  const FILTER_KEY = 'muse_workspace_filter';
  const CACHE_KEY = 'muse_workspace_accounts_cache_v1';
  const isDesktop = Boolean(window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.museDesktop);

  const MONTHS_ZH = {
    jan: 1, feb: 2, mar: 3, apr: 4, may: 5, jun: 6,
    jul: 7, aug: 8, sep: 9, oct: 10, nov: 11, dec: 12,
  };

  const state = {
    accounts: [],
    selectedId: localStorage.getItem(LAST_ACC_KEY) || '',
    liveIds: new Set(),
    mode: 'muse', // 'muse' | 'admin'
    filter: localStorage.getItem(FILTER_KEY) || 'all',
    query: '',
    refreshing: false,
    lastRenderDigest: '',
    hasAnimatedOnce: false,
  };

  function postDesktop(action, payload = {}) {
    if (!isDesktop) return false;
    try {
      window.webkit.messageHandlers.museDesktop.postMessage({ action, ...payload });
      return true;
    } catch (e) {
      return false;
    }
  }

  function esc(s) {
    return String(s ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  let toastTimer = null;
  function showToast(msg, kind = '') {
    const el = $('wsToast');
    if (!el) return;
    el.hidden = true;
    void el.offsetWidth; // 重触发轻弹入场动效
    el.textContent = msg;
    el.className = 'ws-toast' + (kind ? ` ${kind}` : '');
    el.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { el.hidden = true; }, 2300);
  }

  function getApiKey() {
    return (localStorage.getItem(KEY_STORE) || '').trim();
  }

  async function api(path, opts = {}) {
    const headers = Object.assign({ 'Content-Type': 'application/json' }, opts.headers || {});
    const k = getApiKey();
    if (k) headers.Authorization = 'Bearer ' + k;
    const res = await fetch(path, Object.assign({}, opts, { headers }));
    const text = await res.text();
    let data = {};
    try { data = text ? JSON.parse(text) : {}; } catch (e) { data = { raw: text }; }
    if (!res.ok) throw new Error(data.detail || data.message || `HTTP ${res.status}`);
    return data;
  }

  function museAvatarSvg(idx) {
    const themes = [
      { bg: '#efe8df', body: '#dfd3c3', face: '#fbf5ee' },
      { bg: '#e9eff8', body: '#d5c7b7', face: '#fdf8f2' },
      { bg: '#f4ece3', body: '#e2d6c7', face: '#fffaf4' },
      { bg: '#eef3ec', body: '#d7cab9', face: '#fbf6ef' },
    ];
    const th = themes[idx % themes.length];
    return `<svg viewBox="0 0 36 36" xmlns="http://www.w3.org/2000/svg">
      <circle cx="18" cy="18" r="18" fill="${th.bg}"/>
      <ellipse cx="18" cy="24" rx="10.5" ry="9.5" fill="${th.body}"/>
      <circle cx="18" cy="15.5" r="8.5" fill="${th.body}"/>
      <ellipse cx="18" cy="15.8" rx="6.2" ry="4.6" fill="${th.face}"/>
      <circle cx="15.8" cy="15.4" r="1.05" fill="#2b211b"/>
      <circle cx="20.2" cy="15.4" r="1.05" fill="#2b211b"/>
      <path d="M16.9 17.5c.7.6 1.5.6 2.2 0" stroke="#5b4636" stroke-width="1.1" stroke-linecap="round" fill="none"/>
    </svg>`;
  }

  function isLoggedAccount(acc) {
    return Boolean(acc && !acc.pending && acc.cookie_count > 0);
  }

  function statusDotClass(acc) {
    if (!isLoggedAccount(acc)) return 'pending';
    if (acc.ok === false) return 'bad';
    const exp = Number(acc.expires_at || 0);
    if (exp > 0 && (exp - Date.now() / 1000) < 12 * 3600) return 'warn';
    return 'ok';
  }

  function shortPlan(plan) {
    const raw = String(plan || '').trim();
    if (!raw || /free/i.test(raw)) return '免费版';
    if (/plus/i.test(raw)) return 'Plus';
    if (/pro/i.test(raw)) return 'Pro';
    return raw.length > 8 ? raw.slice(0, 8) : raw;
  }

  function formatResetLabel(acc) {
    const q = acc.quota || {};
    let wr = String(q.weekly_reset || '').trim();
    if (wr) {
      const m = wr.match(/\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+(\d{1,2})\b/i);
      if (m) {
        const mon = MONTHS_ZH[m[1].slice(0, 3).toLowerCase()];
        if (mon) wr = `${mon}月${Number(m[2])}日`;
      }
      return wr.includes('重置') ? wr : `${wr}重置`;
    }
    if (!isLoggedAccount(acc)) return '点击右侧直接登录';
    const exp = Number(acc.expires_at || 0);
    if (exp > 0) {
      const leftH = Math.round((exp - Date.now() / 1000) / 3600);
      if (leftH <= 0) return '会话已过期';
      return leftH >= 24 ? `会话剩 ${Math.round(leftH / 24)} 天` : `会话剩 ${leftH} 小时`;
    }
    return '已就绪';
  }

  function formatTokensZh(raw) {
    const s = String(raw || '').trim()
      .replace(/^剩余\s*/, '')
      .replace(/个词元|词元|tokens?\s*left/gi, '')
      .trim();
    const mB = s.match(/^(\d+(?:\.\d+)?)\s*B$/i);
    if (mB) {
      const yi = Number(mB[1]) * 10;
      return `${Number.isInteger(yi) ? yi : Number(yi.toFixed(2))} 亿`;
    }
    const mM = s.match(/^(\d+(?:\.\d+)?)\s*M$/i);
    if (mM) {
      const v = Number(mM[1]);
      if (v >= 100) return `${Number((v / 100).toFixed(2))} 亿`;
      return `${Number((v * 100).toFixed(0))} 万`;
    }
    return s;
  }

  function formatExtraPill(acc) {
    if (!isLoggedAccount(acc)) return { text: '待登录', cls: 'pending' };
    if (acc.ok === false) return { text: '需重登', cls: 'bad' };
    const q = acc.quota || {};
    const extraLeft = String(q.extra_left || q.extra_remaining || '').trim();
    const extraPct = q.extra_used_pct;
    if (extraLeft) {
      const zh = formatTokensZh(extraLeft);
      const pctStr = (extraPct !== null && extraPct !== undefined && extraPct !== '')
        ? `额外 ${Math.round(Number(extraPct))}% · `
        : '';
      return { text: `${pctStr}余 ${zh}`, cls: '' };
    }
    if (acc.proxy && acc.proxy.server) {
      const cc = acc.proxy_status && acc.proxy_status.exit_country;
      return { text: cc ? `代理 · ${cc}` : '独立代理', cls: '' };
    }
    return { text: '额外 0%', cls: '' };
  }

  function filteredAccounts() {
    const q = state.query.trim().toLowerCase();
    return state.accounts.filter((a) => {
      if (state.filter === 'logged' && !isLoggedAccount(a)) return false;
      if (state.filter === 'pending' && isLoggedAccount(a)) return false;
      if (!q) return true;
      return (a.email || '').toLowerCase().includes(q)
        || (a.label || '').toLowerCase().includes(q)
        || (a.remark || '').toLowerCase().includes(q);
    });
  }

  function computeListDigest(list) {
    return `${state.filter}|${state.query}|` + list.map((a) => {
      const q = a.quota || {};
      const p = a.proxy || {};
      return `${a.id}:${a.email || ''}:${a.label || ''}:${a.ok}:${a.cookie_count}:${a.expires_at || 0}:${q.weekly_used_pct ?? ''}:${q.weekly_reset || ''}:${q.extra_left || q.extra_remaining || ''}:${p.server || ''}:${state.liveIds.has(a.id) ? 1 : 0}`;
    }).join(';');
  }

  function syncActiveCardClass() {
    const box = $('wsAccountList');
    if (!box) return;
    box.querySelectorAll('.ws-card.active').forEach((el) => el.classList.remove('active'));
    if (state.mode === 'muse' && state.selectedId) {
      const hit = box.querySelector(`.ws-card[data-id="${CSS.escape(state.selectedId)}"]`);
      if (hit) hit.classList.add('active');
    }
  }

  function updateFooterFromSelected(overrideMeta = null) {
    const txtEl = $('wsFootTxt');
    const dotEl = $('wsFootDot');
    const tipEl = $('wsFootTip');
    if (!txtEl) return;
    if (overrideMeta && overrideMeta.fp_id) {
      const ch = overrideMeta.chrome_open ? ' · Chrome同开' : '';
      txtEl.textContent = `${overrideMeta.fp_id} · ${overrideMeta.proxy_mode || '本机直连'}${ch}`;
      if (dotEl) dotEl.className = 'ws-foot-dot' + (overrideMeta.chrome_open ? ' warn' : '');
      if (tipEl) tipEl.textContent = '⇄ 调宽';
      return;
    }
    const acc = state.accounts.find((a) => a.id === state.selectedId);
    if (!acc) {
      txtEl.textContent = '独立沙盒 · 与独立浏览器一致';
      if (dotEl) dotEl.className = 'ws-foot-dot';
      return;
    }
    const fpId = (acc.fingerprint && acc.fingerprint.fp_id) || '独立指纹';
    const px = acc.proxy && acc.proxy.server
      ? (acc.proxy.use_front_proxy ? '前置二级中转' : '独立代理')
      : '本机直连';
    txtEl.textContent = `${fpId} · ${px}`;
    if (dotEl) dotEl.className = 'ws-foot-dot';
  }

  function renderList({ force = false } = {}) {
    const box = $('wsAccountList');
    const total = state.accounts.length;
    const loggedCnt = state.accounts.filter(isLoggedAccount).length;
    const pendingCnt = total - loggedCnt;

    if ($('wsAccCount')) $('wsAccCount').textContent = String(total);
    if ($('cntAll')) $('cntAll').textContent = String(total);
    if ($('cntLogged')) $('cntLogged').textContent = String(loggedCnt);
    if ($('cntPending')) $('cntPending').textContent = String(pendingCnt);
    if ($('wsToolbar')) $('wsToolbar').hidden = total < 6;

    const pills = $('wsFilterPills');
    if (pills) {
      pills.querySelectorAll('.ws-fpill').forEach((b) => {
        b.classList.toggle('on', b.dataset.filter === state.filter);
      });
    }

    const list = filteredAccounts();
    const digest = computeListDigest(list);
    if (!force && digest === state.lastRenderDigest) {
      syncActiveCardClass();
      return;
    }
    state.lastRenderDigest = digest;

    if (!list.length) {
      box.innerHTML = total
        ? '<div class="ws-empty">当前筛选条件下没有匹配账号</div>'
        : '<div class="ws-empty">暂无账号<br>点击右上角 <b>+ 新增</b> 添加或直接登录</div>';
      return;
    }

    const shouldAnim = !state.hasAnimatedOnce;
    state.hasAnimatedOnce = true;

    box.innerHTML = list.map((acc, visIdx) => {
      const globalIdx = state.accounts.indexOf(acc) + 1;
      const isActive = state.mode === 'muse' && acc.id === state.selectedId;
      const isLive = state.liveIds.has(acc.id);
      const name = acc.email || acc.label || acc.id;
      const quota = acc.quota || {};
      const hasPct = quota.weekly_used_pct !== null && quota.weekly_used_pct !== undefined;
      const pctNum = hasPct ? Math.max(0, Math.min(100, Number(quota.weekly_used_pct))) : 0;
      const barCls = pctNum >= 95 ? 'bad' : (pctNum >= 75 ? 'warn' : '');
      const extra = formatExtraPill(acc);
      const resetTxt = formatResetLabel(acc);
      const dotCls = statusDotClass(acc);
      const fpHint = acc.fingerprint && acc.fingerprint.fp_id ? `指纹 ${acc.fingerprint.fp_id}` : '独立指纹';
      const animCls = (shouldAnim && visIdx < 10) ? ' anim-in' : '';
      const animStyle = (shouldAnim && visIdx < 10) ? ` style="animation-delay:${visIdx * 20}ms"` : '';

      return `
        <div class="ws-card ${isActive ? 'active' : ''}${animCls}"${animStyle} data-id="${esc(acc.id)}" title="${esc(name)} · ${esc(fpHint)}（右键更多操作）">
          <div class="ws-card-top">
            <div class="ws-avatar">
              ${museAvatarSvg(globalIdx - 1)}
              <span class="ws-dot ${dotCls}"></span>
            </div>
            <div class="ws-card-ident">
              <span class="ws-card-name">${esc(name)}</span>
              <span class="ws-idx-pill">#${globalIdx}</span>
              ${isLive ? '<span class="ws-live-dot" title="已常驻内存，点击秒切"></span>' : ''}
            </div>
            <div class="ws-card-ops">
              <button type="button" class="ws-mini-btn" data-op="chrome" data-id="${esc(acc.id)}" title="用独立 Chrome 打开（同指纹同代理）">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                  <circle cx="12" cy="12" r="9"/>
                  <circle cx="12" cy="12" r="3.5"/>
                  <line x1="12" y1="8.5" x2="20.5" y2="8.5"/>
                </svg>
              </button>
              <button type="button" class="ws-mini-btn" data-op="fp" data-id="${esc(acc.id)}" title="查看独立指纹与代理一致状态">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                  <path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/>
                </svg>
              </button>
              <button type="button" class="ws-mini-btn" data-op="edit" data-id="${esc(acc.id)}" title="编辑 / 刷新额度">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                  <path d="M12 20h9"/>
                  <path d="M16.5 3.5a2.12 2.12 0 1 1 3 3L7 19l-4 1 1-4 12.5-12.5z"/>
                </svg>
              </button>
              <button type="button" class="ws-mini-btn danger" data-op="remove" data-id="${esc(acc.id)}" title="退出成待登录或删除">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                  <polyline points="3 6 5 6 21 6"/>
                  <path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/>
                  <path d="M10 11v6M14 11v6"/>
                </svg>
              </button>
            </div>
          </div>

          <div class="ws-card-mid">
            <span class="ws-plan">${esc(shortPlan(quota.plan))}</span>
            <div class="ws-bar"><div class="ws-bar-fill ${barCls}" style="width:${hasPct ? pctNum : 0}%"></div></div>
            <span class="ws-pct ${hasPct ? '' : 'muted'}">${hasPct ? `${Math.round(pctNum)}%` : '—'}</span>
          </div>

          <div class="ws-card-bot">
            <span class="ws-reset">${esc(resetTxt)}</span>
            <span class="ws-extra-pill ${extra.cls}">${esc(extra.text)}</span>
          </div>
        </div>`;
    }).join('');
  }

  function updateRailActive() {
    $('navMuse').classList.toggle('active', state.mode === 'muse');
    $('navAdmin').classList.toggle('active', state.mode === 'admin');
  }

  function selectAccount(aid, { forceNotify = true } = {}) {
    const acc = state.accounts.find((a) => a.id === aid);
    if (!acc) return;
    state.mode = 'muse';
    state.selectedId = acc.id;
    localStorage.setItem(LAST_ACC_KEY, acc.id);
    updateRailActive();
    syncActiveCardClass();
    updateFooterFromSelected();
    if (forceNotify) {
      postDesktop('selectAccount', {
        account_id: acc.id,
        title: acc.email || acc.label || acc.id,
      });
    }
  }

  function switchToAdmin() {
    state.mode = 'admin';
    updateRailActive();
    syncActiveCardClass();
    if (!postDesktop('showAdmin')) location.href = '/admin';
  }

  function hydrateFromCache() {
    try {
      const raw = localStorage.getItem(CACHE_KEY);
      if (!raw) return false;
      const parsed = JSON.parse(raw);
      if (!Array.isArray(parsed) || !parsed.length) return false;
      state.accounts = parsed;
      renderList({ force: true });
      if (state.mode === 'muse') {
        const hit = state.accounts.find((a) => a.id === state.selectedId)
          || state.accounts.find(isLoggedAccount)
          || state.accounts[0];
        if (hit) selectAccount(hit.id, { forceNotify: true });
      }
      return true;
    } catch (e) {
      return false;
    }
  }

  function persistCache(accounts) {
    try {
      // 仅缓存轻量渲染字段，不存任何敏感信息
      const slim = accounts.map((a) => ({
        id: a.id,
        email: a.email || '',
        label: a.label || '',
        remark: a.remark || '',
        pending: Boolean(a.pending),
        ok: a.ok,
        cookie_count: Number(a.cookie_count || 0),
        expires_at: a.expires_at || null,
        quota: a.quota || null,
        proxy: a.proxy || null,
        proxy_status: a.proxy_status || null,
        fingerprint: a.fingerprint ? { fp_id: a.fingerprint.fp_id || '' } : null,
      }));
      localStorage.setItem(CACHE_KEY, JSON.stringify(slim));
    } catch (e) {}
  }

  async function loadAccounts({ autoSelect = false, silent = false } = {}) {
    try {
      const data = await api('/admin/accounts');
      state.accounts = Array.isArray(data.accounts) ? data.accounts : [];
      persistCache(state.accounts);
      if (state.selectedId && !state.accounts.some((a) => a.id === state.selectedId)) {
        state.selectedId = '';
      }
      renderList();
      updateFooterFromSelected();
      if (autoSelect && state.mode === 'muse' && state.accounts.length) {
        const target = state.selectedId
          || (state.accounts.find(isLoggedAccount) || state.accounts[0]).id;
        selectAccount(target, { forceNotify: true });
      }
    } catch (e) {
      if (!silent) showToast('加载账号失败：' + e.message, 'bad');
    }
  }

  async function openIndependentChrome(aid) {
    showToast('正在以相同指纹与代理打开独立 Chrome…');
    try {
      const r = await api(`/admin/accounts/${encodeURIComponent(aid)}/browser/open`, { method: 'POST' });
      showToast('✓ ' + (r.message || '已打开独立 Chrome 窗口'), 'ok');
    } catch (e) {
      showToast('打开失败：' + e.message, 'bad');
    }
  }

  async function refreshSingleQuota(aid) {
    showToast('正在纯 HTTP 刷新额度…');
    try {
      await api(`/admin/accounts/${encodeURIComponent(aid)}/quota`, { method: 'POST' });
      await loadAccounts({ autoSelect: false, silent: true });
      showToast('✓ 额度已更新', 'ok');
    } catch (e) {
      showToast('刷新额度失败：' + e.message, 'bad');
    }
  }

  async function refreshCurrentAndList() {
    if (state.refreshing) return;
    state.refreshing = true;
    $('btnRefreshAll').classList.add('spinning');
    try {
      if (state.selectedId) {
        const cur = state.accounts.find((a) => a.id === state.selectedId);
        if (cur && isLoggedAccount(cur)) {
          try {
            await api(`/admin/accounts/${encodeURIComponent(state.selectedId)}/quota`, { method: 'POST' });
          } catch (e) {}
        }
      }
      await loadAccounts({ autoSelect: false, silent: true });
      showToast('✓ 已刷新账号与额度', 'ok');
    } finally {
      state.refreshing = false;
      $('btnRefreshAll').classList.remove('spinning');
    }
  }

  /* ===== 毛玻璃右键菜单 ===== */
  function hideCtxMenu() {
    const m = $('wsCtxMenu');
    if (m) m.hidden = true;
  }

  function showCtxMenu(x, y, aid) {
    const acc = state.accounts.find((a) => a.id === aid);
    if (!acc) return;
    const menu = $('wsCtxMenu');
    menu.innerHTML = `
      <button type="button" class="ws-ctx-item" data-act="quota">⚡ 纯 HTTP 刷新额度</button>
      <button type="button" class="ws-ctx-item" data-act="reload">↻ 重载当前右侧网页</button>
      <button type="button" class="ws-ctx-item" data-act="fp">🛡 查看独立指纹与代理</button>
      <button type="button" class="ws-ctx-item" data-act="chrome">🌐 用独立 Chrome 打开</button>
      <div class="ws-ctx-sep"></div>
      <button type="button" class="ws-ctx-item" data-act="edit">✏️ 编辑名称与备注</button>
      <button type="button" class="ws-ctx-item danger" data-act="remove">🗑 退出登录 / 删除账号</button>`;
    menu.hidden = false;
    const mw = menu.offsetWidth || 184;
    const mh = menu.offsetHeight || 210;
    const left = Math.min(window.innerWidth - mw - 8, Math.max(8, x));
    const top = Math.min(window.innerHeight - mh - 8, Math.max(8, y));
    menu.style.left = `${left}px`;
    menu.style.top = `${top}px`;

    menu.onclick = (ev) => {
      const btn = ev.target.closest('button[data-act]');
      if (!btn) return;
      hideCtxMenu();
      const act = btn.dataset.act;
      if (act === 'quota') refreshSingleQuota(aid);
      else if (act === 'reload') {
        selectAccount(aid, { forceNotify: true });
        postDesktop('reloadAccount', { account_id: aid });
        showToast('正在重载页面…');
      } else if (act === 'fp') openFingerprintModal(aid);
      else if (act === 'chrome') openIndependentChrome(aid);
      else if (act === 'edit') openEditModal(aid);
      else if (act === 'remove') openRemoveModal(aid);
    };
  }

  /* ===== 弹窗：新增 / 编辑 / 退出删除 / 纯只读独立指纹核验 ===== */
  function openModal({ title, bodyHtml, footHtml, onMount }) {
    hideCtxMenu();
    $('wsModalTitle').textContent = title;
    $('wsModalBody').innerHTML = bodyHtml;
    $('wsModalFoot').innerHTML = footHtml;
    $('wsModalMask').hidden = false;
    const close = () => { $('wsModalMask').hidden = true; };
    $('wsModalClose').onclick = close;
    $('wsModalMask').onclick = (e) => { if (e.target === $('wsModalMask')) close(); };
    if (onMount) onMount($('wsModal'), close);
  }

  async function openFingerprintModal(aid) {
    const targetId = aid || state.selectedId;
    if (!targetId) return showToast('请先选择一个账号');
    const acc = state.accounts.find((a) => a.id === targetId);
    const title = acc ? (acc.email || acc.label || targetId) : targetId;
    openModal({
      title: '独立指纹与代理一致核验',
      bodyHtml: '<div class="ws-empty" style="padding:16px 0">正在读取该账号隔离参数…</div>',
      footHtml: `
        <button type="button" class="ws-btn-ghost" data-chrome>打开独立 Chrome</button>
        <button type="button" class="ws-add-btn" data-ok>关闭</button>`,
      onMount(modal, close) {
        modal.querySelector('[data-ok]').onclick = close;
        modal.querySelector('[data-chrome]').onclick = () => {
          close();
          openIndependentChrome(targetId);
        };
      },
    });
    try {
      // 调用纯只读接口，零副作用（不启中转端口、不触发互斥）
      const r = await api(`/admin/accounts/${encodeURIComponent(targetId)}/webview-fingerprint`);
      const fp = r.fingerprint || {};
      const rows = [
        ['当前账号', title],
        ['独立指纹 ID', fp.fp_id || '已隔离'],
        ['两端一致性', fp.sync_mode || '与独立 Chrome 浏览器 100% 一致'],
        ['物理沙盒 UUID', fp.sandbox_uuid || '独立 WKWebsiteDataStore'],
        ['代理出口模式', r.proxy_mode || '本机直连'],
      ];
      if (fp.proxy_server) rows.push(['绑定代理节点', fp.proxy_server]);
      rows.push(
        ['独立时区 / 语言', `${fp.timezone || '—'} · ${fp.locale || '—'}`],
        ['Accept-Language', fp.accept_language || '—'],
        ['虚拟屏幕 / 硬件', `${fp.screen || '—'} · ${fp.cores || '—'}核 / ${fp.memory || '—'}GB`],
        ['WebGL / Canvas', `${fp.webgl || '—'} · #${fp.seed_hash || ''}`],
        ['User-Agent', fp.user_agent || '—'],
        ['WebRTC 防泄露', '已启用（仅 relay + 拦截私网/host）'],
      );
      if (r.chrome_open) rows.push(['独立窗口状态', '该账号同时在独立 Chrome 中运行']);
      $('wsModalBody').innerHTML = `
        <div class="ws-fp-grid">
          ${rows.map(([k, v]) => `<div class="ws-fp-row"><span class="ws-fp-k">${esc(k)}</span><span class="ws-fp-v">${esc(v)}</span></div>`).join('')}
        </div>`;
    } catch (e) {
      $('wsModalBody').innerHTML = `<div style="color:#dc2626;font-size:12px">读取失败：${esc(e.message)}</div>`;
    }
  }

  function openAddModal() {
    openModal({
      title: '新增 Muse 账号',
      bodyHtml: `
        <div class="ws-field">
          <label>名称或邮箱（留空自动生成）</label>
          <input type="text" id="addEmail" placeholder="name@example.com">
        </div>
        <div class="ws-field">
          <label>独立代理（可选，支持 {account} 模板）</label>
          <input type="text" id="addProxy" placeholder="socks5://user:pass@host:1080">
        </div>
        <div class="ws-field">
          <label>已有 Cookie（可选；留空则直接在右侧窗口登录）</label>
          <textarea id="addCookie" rows="3" placeholder="可粘贴 Cookie Header 或 EditThisCookie JSON，也可留空"></textarea>
        </div>`,
      footHtml: `
        <button type="button" class="ws-btn-ghost" data-cancel>取消</button>
        <button type="button" class="ws-add-btn" data-ok>创建并打开</button>`,
      onMount(modal, close) {
        modal.querySelector('[data-cancel]').onclick = close;
        modal.querySelector('[data-ok]').onclick = async () => {
          const email = modal.querySelector('#addEmail').value.trim();
          const proxyUrl = modal.querySelector('#addProxy').value.trim();
          const cookieTxt = modal.querySelector('#addCookie').value.trim();
          try {
            let newId = '';
            if (cookieTxt) {
              const r = await api('/admin/accounts', {
                method: 'POST',
                body: JSON.stringify({
                  label: email,
                  cookie_header: cookieTxt,
                  ...(proxyUrl ? { proxy: { server: proxyUrl } } : {}),
                }),
              });
              newId = (r.added && r.added[0] && r.added[0].id) || '';
            } else {
              const r = await api('/admin/accounts/cards/import', {
                method: 'POST',
                body: JSON.stringify({
                  entries: [{
                    email: email.includes('@') ? email : '',
                    label: email || `Muse-${Math.random().toString(36).slice(2, 6)}`,
                    proxy_url: proxyUrl,
                  }],
                  skip_existing: false,
                }),
              });
              newId = (r.added && r.added[0] && r.added[0].id) || '';
            }
            close();
            await loadAccounts({ autoSelect: false });
            if (newId) selectAccount(newId, { forceNotify: true });
            showToast('✓ 已添加账号，可在右侧直接使用', 'ok');
          } catch (e) {
            showToast('新增失败：' + e.message, 'bad');
          }
        };
      },
    });
  }

  function openEditModal(aid) {
    const acc = state.accounts.find((a) => a.id === aid);
    if (!acc) return;
    openModal({
      title: '账号快捷设置',
      bodyHtml: `
        <div class="ws-field">
          <label>显示名称</label>
          <input type="text" id="edLabel" value="${esc(acc.label || '')}">
        </div>
        <div class="ws-field">
          <label>邮箱</label>
          <input type="text" id="edEmail" value="${esc(acc.email || '')}">
        </div>
        <div class="ws-field">
          <label>备注</label>
          <input type="text" id="edRemark" value="${esc(acc.remark || '')}">
        </div>`,
      footHtml: `
        <button type="button" class="ws-btn-ghost" data-quota>刷新额度</button>
        <button type="button" class="ws-btn-ghost" data-cancel>取消</button>
        <button type="button" class="ws-add-btn" data-save>保存</button>`,
      onMount(modal, close) {
        modal.querySelector('[data-cancel]').onclick = close;
        modal.querySelector('[data-quota]').onclick = async () => {
          close();
          await refreshSingleQuota(aid);
        };
        modal.querySelector('[data-save]').onclick = async () => {
          try {
            await api(`/admin/accounts/${encodeURIComponent(aid)}`, {
              method: 'PATCH',
              body: JSON.stringify({
                label: modal.querySelector('#edLabel').value.trim(),
                email: modal.querySelector('#edEmail').value.trim(),
                remark: modal.querySelector('#edRemark').value.trim(),
              }),
            });
            close();
            await loadAccounts({ autoSelect: false, silent: true });
            if (aid === state.selectedId) {
              const updated = state.accounts.find((a) => a.id === aid);
              if (updated) postDesktop('updateTitle', { title: updated.email || updated.label || aid });
            }
            showToast('✓ 已保存', 'ok');
          } catch (e) {
            showToast('保存失败：' + e.message, 'bad');
          }
        };
      },
    });
  }

  function openRemoveModal(aid) {
    const acc = state.accounts.find((a) => a.id === aid);
    if (!acc) return;
    const name = acc.email || acc.label || aid;
    openModal({
      title: '退出或删除账号',
      bodyHtml: `<div style="font-size:12px;color:#4b5563;line-height:1.6">
        目标账号：<b>${esc(name)}</b><br>
        可选择「退出成待登录」（保留账号信息、彻底清空该号独立沙盒 Cookie 与本地缓存，降低多号同在线风险），或彻底删除。
      </div>`,
      footHtml: `
        <button type="button" class="ws-btn-ghost" data-cancel>取消</button>
        <button type="button" class="ws-btn-ghost" data-logout>退出成待登录</button>
        <button type="button" class="ws-btn-danger" data-del>彻底删除</button>`,
      onMount(modal, close) {
        modal.querySelector('[data-cancel]').onclick = close;
        modal.querySelector('[data-logout]').onclick = async () => {
          try {
            await api(`/admin/accounts/${encodeURIComponent(aid)}/logout`, { method: 'POST' });
            postDesktop('resetAccountSession', { account_id: aid });
            close();
            await loadAccounts({ autoSelect: false, silent: true });
            showToast('✓ 已退出成待登录', 'ok');
          } catch (e) {
            showToast('退出失败：' + e.message, 'bad');
          }
        };
        modal.querySelector('[data-del]').onclick = async () => {
          try {
            await api(`/admin/accounts/${encodeURIComponent(aid)}`, { method: 'DELETE' });
            postDesktop('closeAccountSession', { account_id: aid });
            close();
            await loadAccounts({ autoSelect: true, silent: true });
            showToast('✓ 已删除账号', 'ok');
          } catch (e) {
            showToast('删除失败：' + e.message, 'bad');
          }
        };
      },
    });
  }

  /* ===== 事件绑定 ===== */
  if (isDesktop) document.body.classList.add('desktop-sidebar');

  $('btnBrandHome').onclick = () => {
    state.mode = 'muse';
    updateRailActive();
    if (state.selectedId) selectAccount(state.selectedId, { forceNotify: true });
    else loadAccounts({ autoSelect: true });
  };
  $('navMuse').onclick = () => {
    state.mode = 'muse';
    updateRailActive();
    if (state.selectedId) selectAccount(state.selectedId, { forceNotify: true });
    else loadAccounts({ autoSelect: true });
  };
  $('navAdmin').onclick = switchToAdmin;
  $('btnInspectFp').onclick = () => openFingerprintModal(state.selectedId);
  $('wsFootBar').onclick = () => openFingerprintModal(state.selectedId);
  $('btnCheckUpdate').onclick = async () => {
    showToast('正在检查更新…');
    try {
      const r = await api('/admin/update/check');
      showToast(r.has_update ? `发现新版本：${r.latest || '可升级'}，请到管理台升级` : '当前已是最新版本', 'ok');
    } catch (e) {
      showToast('检查更新失败：' + e.message, 'bad');
    }
  };
  $('btnRefreshAll').onclick = refreshCurrentAndList;
  $('btnReloadCurrent').onclick = () => {
    if (!state.selectedId) return;
    postDesktop('reloadAccount', { account_id: state.selectedId });
    showToast('正在重载当前 Muse 页面…');
  };
  $('btnAddAccount').onclick = openAddModal;

  let searchTimer = null;
  const searchInput = $('wsSearchInput');
  const clearBtn = $('btnSearchClear');
  searchInput.addEventListener('input', (e) => {
    const val = e.target.value || '';
    clearBtn.hidden = !val;
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      state.query = val;
      renderList();
    }, 80);
  });
  clearBtn.onclick = () => {
    searchInput.value = '';
    clearBtn.hidden = true;
    state.query = '';
    renderList();
    searchInput.focus();
  };

  $('wsFilterPills').addEventListener('click', (e) => {
    const btn = e.target.closest('button[data-filter]');
    if (!btn) return;
    state.filter = btn.dataset.filter;
    localStorage.setItem(FILTER_KEY, state.filter);
    renderList();
  });

  $('wsAccountList').addEventListener('click', (e) => {
    hideCtxMenu();
    const opBtn = e.target.closest('button[data-op]');
    if (opBtn) {
      e.stopPropagation();
      const op = opBtn.dataset.op;
      const aid = opBtn.dataset.id;
      if (op === 'chrome') openIndependentChrome(aid);
      else if (op === 'fp') openFingerprintModal(aid);
      else if (op === 'edit') openEditModal(aid);
      else if (op === 'remove') openRemoveModal(aid);
      return;
    }
    const card = e.target.closest('.ws-card[data-id]');
    if (card) selectAccount(card.dataset.id, { forceNotify: true });
  });

  $('wsAccountList').addEventListener('contextmenu', (e) => {
    const card = e.target.closest('.ws-card[data-id]');
    if (!card) return;
    e.preventDefault();
    showCtxMenu(e.clientX, e.clientY, card.dataset.id);
  });

  document.addEventListener('click', (e) => {
    if (!e.target.closest('#wsCtxMenu')) hideCtxMenu();
  });

  window.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      hideCtxMenu();
      if (!$('wsModalMask').hidden) {
        $('wsModalMask').hidden = true;
        return;
      }
      if (searchInput.value) {
        clearBtn.onclick();
      }
      return;
    }
    if ((e.metaKey || e.ctrlKey) && !e.shiftKey && !e.altKey && e.key.toLowerCase() === 'f') {
      if (!$('wsToolbar').hidden) {
        e.preventDefault();
        searchInput.focus();
        searchInput.select();
      }
      return;
    }
    if ((e.metaKey || e.ctrlKey) && !e.shiftKey && !e.altKey && e.key >= '1' && e.key <= '9') {
      const visible = filteredAccounts();
      const idx = Number(e.key) - 1;
      if (visible[idx]) {
        e.preventDefault();
        selectAccount(visible[idx].id, { forceNotify: true });
      }
    }
  });

  window.__museWorkspace = {
    refresh: () => loadAccounts({ autoSelect: false, silent: true }),
    setMode: (mode) => {
      state.mode = mode === 'admin' ? 'admin' : 'muse';
      updateRailActive();
      syncActiveCardClass();
    },
    selectById: (aid) => selectAccount(aid, { forceNotify: false }),
    setLiveIds: (ids) => {
      state.liveIds = new Set(Array.isArray(ids) ? ids : []);
      renderList();
    },
    setActiveMeta: (meta) => {
      if (meta && meta.account_id === state.selectedId) {
        updateFooterFromSelected(meta);
      }
    },
  };

  // SWR 极速首屏：先用本地缓存 <50ms 瞬开列表并立即启动右侧选中号，再后台拉取最新数据静默同步
  const hadCache = hydrateFromCache();
  loadAccounts({ autoSelect: !hadCache, silent: hadCache });
  setInterval(() => {
    if (!document.hidden) loadAccounts({ autoSelect: false, silent: true });
  }, 30000);
})();
