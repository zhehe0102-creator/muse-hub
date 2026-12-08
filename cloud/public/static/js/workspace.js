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
  const ONLINE_LIMIT_KEY = 'muse_ws_online_limit_v2'; // 默认 0=不限制同时在线数量，支持任意正整数自定义上限
  const isDesktop = Boolean(window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.museDesktop);

  function loadOnlineLimit() {
    const raw = localStorage.getItem(ONLINE_LIMIT_KEY);
    if (raw === null || raw === '') return 0;
    const n = Math.floor(Number(raw));
    return Number.isFinite(n) && n >= 0 ? n : 0;
  }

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
    onlineLimit: loadOnlineLimit(),
    activeLogin: null, // { jobId, accountId, label, stage, progress, status, mode, modeLabel, pageHint, forceSolo, promptedCode, timer }
    loggingOutIds: new Set(),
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

  function isRichAccount(a) {
    if (!isLoggedAccount(a) || a.ok === false) return false;
    const q = a.quota || {};
    const pct = q.weekly_used_pct;
    const extraLeft = String(q.extra_left || q.extra_remaining || '').trim();
    if (extraLeft && !/^0(?:\.0+)?$/.test(extraLeft)) return true;
    return pct === null || pct === undefined || Number(pct) < 85;
  }

  function isBadAccount(a) {
    return isLoggedAccount(a) && a.ok === false;
  }

  function filteredAccounts() {
    const q = state.query.trim().toLowerCase();
    return state.accounts.filter((a) => {
      if (state.filter === 'logged' && !isLoggedAccount(a)) return false;
      if (state.filter === 'rich' && !isRichAccount(a)) return false;
      if (state.filter === 'pending' && isLoggedAccount(a)) return false;
      if (state.filter === 'bad' && !isBadAccount(a)) return false;
      if (!q) return true;
      return (a.email || '').toLowerCase().includes(q)
        || (a.label || '').toLowerCase().includes(q)
        || (a.remark || '').toLowerCase().includes(q)
        || ((a.tags || []).join(' ').toLowerCase().includes(q));
    });
  }

  function computeListDigest(list) {
    const al = state.activeLogin;
    const alSig = al ? `${al.accountId}:${al.status}:${al.progress}` : '';
    const loSig = Array.from(state.loggingOutIds).sort().join(',');
    return `${state.filter}|${state.query}|${alSig}|${loSig}|` + list.map((a) => {
      const q = a.quota || {};
      const p = a.proxy || {};
      const fp = (a.fingerprint && a.fingerprint.fp_id) || '';
      const iso = a.isolation || {};
      return `${a.id}:${a.email || ''}:${a.label || ''}:${a.remark || ''}:${a.pending ? 1 : 0}:${a.ok}:${a.cookie_count}:${a.expires_at || 0}:${q.plan || ''}:${q.weekly_used_pct ?? ''}:${q.weekly_reset || ''}:${q.extra_left || q.extra_remaining || ''}:${p.server || ''}:${fp}:${iso.exit_country || ''}:${state.liveIds.has(a.id) ? 1 : 0}`;
    }).join(';');
  }

  function renderGuardBar() {
    const pill = $('btnOnlineGuard');
    const lbl = $('wsGuardLabel');
    const quickBtn = $('btnGuardQuickLogout');
    const logged = state.accounts.filter(isLoggedAccount);
    if (pill && lbl) {
      const lim = state.onlineLimit;
      pill.classList.toggle('on', lim > 0);
      if (lim > 0) lbl.textContent = `同时在线上限：${lim} 号`;
      else lbl.textContent = '同时在线：不限（自定义）';
    }
    if (quickBtn) {
      if (logged.length > 1) {
        quickBtn.hidden = false;
        quickBtn.textContent = `仅留当前 (退${logged.length - 1})`;
        quickBtn.title = `一键退出除当前号外的其余 ${logged.length - 1} 个已登录账号，避免过度登录`;
        quickBtn.dataset.act = 'others';
      } else if (logged.length === 1 && state.selectedId === logged[0].id) {
        quickBtn.hidden = false;
        quickBtn.textContent = '退出当前';
        quickBtn.title = '一键退出当前已登录账号并清空沙盒';
        quickBtn.dataset.act = 'current';
      } else {
        quickBtn.hidden = true;
      }
    }
  }

  function renderAutoLoginBanner() {
    const box = $('wsAutoLoginBanner');
    if (!box) return;
    const al = state.activeLogin;
    if (!al) {
      box.hidden = true;
      return;
    }
    box.hidden = false;
    const isWait = al.status === 'waiting_code';
    box.classList.toggle('waitcode', isWait);
    if ($('wsAlName')) $('wsAlName').textContent = (isWait ? '待输入验证码：' : '自动登录：') + al.label;
    if ($('wsAlStage')) $('wsAlStage').textContent = al.stage || '正在自动登录…';
    if ($('wsAlFill')) $('wsAlFill').style.width = `${Math.max(8, Math.min(100, Number(al.progress || 10)))}%`;
    if ($('wsAlAction')) $('wsAlAction').textContent = isWait ? '输验证码' : '详情';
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
    const richCnt = state.accounts.filter(isRichAccount).length;
    const badCnt = state.accounts.filter(isBadAccount).length;
    const pendingCnt = total - loggedCnt;

    if ($('wsAccCount')) $('wsAccCount').textContent = String(total);
    if ($('cntAll')) $('cntAll').textContent = String(total);
    if ($('cntLogged')) $('cntLogged').textContent = String(loggedCnt);
    if ($('cntRich')) $('cntRich').textContent = String(richCnt);
    if ($('cntPending')) $('cntPending').textContent = String(pendingCnt);
    if ($('cntBad')) $('cntBad').textContent = String(badCnt);
    if ($('wsToolbar')) $('wsToolbar').hidden = total < 4;
    // 账号总数 < 4 隐藏筛选栏时，自动复位缓存的非 all 筛选条件，防止列表被锁死为空
    if (total < 4 && state.filter !== 'all') {
      state.filter = 'all';
      try { localStorage.setItem(FILTER_KEY, 'all'); } catch (e) {}
    }
    renderGuardBar();
    renderAutoLoginBanner();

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
    const prevScrollTop = box.scrollTop;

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
      const logged = isLoggedAccount(acc);
      const needsLogin = !logged || acc.ok === false;
      const isAlThis = Boolean(state.activeLogin && state.activeLogin.accountId === acc.id);
      const isLoggingOut = state.loggingOutIds.has(acc.id);

      // 已登录健康账号不再在卡片顶部悬停栏放显眼的红色「退出」大按钮，避免切号时误触；
      // 退出登录统一收口到右侧「退出/删除」弹窗或右键菜单（且均带二次确认保护）
      const primaryOpBtn = logged && acc.ok !== false
        ? ''
        : `<button type="button" class="ws-mini-btn login-chip" data-op="${isAlThis ? 'autologin-view' : 'autologin'}" data-id="${esc(acc.id)}" title="无头自动登录并无感切入（受防多登保护）">
             <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round">
               <polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/>
             </svg>
             <span>${isAlThis ? '进度' : (acc.ok === false ? '重登' : '自动登')}</span>
           </button>`;

      let botRightHtml = `<span class="ws-extra-pill ${extra.cls}">${esc(extra.text)}</span>`;
      if (isAlThis) {
        const isWait = state.activeLogin.status === 'waiting_code';
        const alPct = Math.max(8, Math.min(99, Math.round(Number(state.activeLogin.progress || 10))));
        botRightHtml = isWait
          ? `<button type="button" class="ws-act-pill waitcode" data-op="autologin-view" data-id="${esc(acc.id)}" title="点击输入邮箱收到的 6 位验证码">✉️ 输验证码</button>`
          : `<button type="button" class="ws-act-pill loading" data-op="autologin-view" data-id="${esc(acc.id)}" title="点击查看自动登录实时进度"><span class="ws-mini-spin"></span>登录中 ${alPct}%</button>`;
      } else if (needsLogin && acc.email) {
        botRightHtml = `<button type="button" class="ws-act-pill ${acc.ok === false ? 'relogin' : 'login'}" data-op="autologin" data-id="${esc(acc.id)}" title="无头自动登录并无感切入（成功后按防多登策略自动处理旧号）">⚡ ${acc.ok === false ? '自动重登' : '自动登录'}</button>`;
      }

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
              ${primaryOpBtn}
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
              <button type="button" class="ws-mini-btn danger" data-op="remove" data-id="${esc(acc.id)}" title="安全退出登录或删除账号（带二次确认，防误触）">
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
            ${botRightHtml}
          </div>
        </div>`;
    }).join('');
    box.scrollTop = prevScrollTop;
  }

  function updateRailActive() {
    $('navMuse').classList.toggle('active', state.mode === 'muse');
    $('navAdmin').classList.toggle('active', state.mode === 'admin');
  }

  function selectAccount(aid, { forceNotify = true, forceRefresh = false } = {}) {
    const acc = state.accounts.find((a) => a.id === aid);
    if (!acc) return;
    state.mode = 'muse';
    state.selectedId = acc.id;
    localStorage.setItem(LAST_ACC_KEY, acc.id);
    updateRailActive();
    syncActiveCardClass();
    updateFooterFromSelected();
    renderGuardBar();
    if (forceNotify) {
      postDesktop('selectAccount', {
        account_id: acc.id,
        title: acc.email || acc.label || acc.id,
        force_refresh: Boolean(forceRefresh),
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
        last_used: a.last_used || 0,
        synced_at: a.synced_at || 0,
        has_password: Boolean(a.has_password),
        login_type: a.login_type || '',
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
      let selectedInvalidated = false;
      if (state.selectedId && !state.accounts.some((a) => a.id === state.selectedId)) {
        state.selectedId = '';
        selectedInvalidated = true;
      }
      renderList();
      updateFooterFromSelected();
      if ((autoSelect || selectedInvalidated) && state.mode === 'muse' && state.accounts.length) {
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

  function confirmLogoutAccount(aid) {
    const acc = state.accounts.find((x) => x.id === aid);
    if (!acc) return;
    const name = acc.email || acc.label || aid;
    openModal({
      title: '确认退出登录？',
      bodyHtml: `<div style="font-size:12.5px;color:var(--text-2);line-height:1.65">
        确定将 <b>${esc(name)}</b> 退出登录并转为待登录吗？<br>
        将清空该账号独立沙盒的 Cookie 与缓存，但<b>完整保留账号凭据、指纹与代理配置</b>，随时可一键自动重登。
      </div>`,
      footHtml: `
        <button type="button" class="ws-btn-ghost" data-cancel>取消</button>
        <button type="button" class="ws-btn-danger" data-confirm-logout>确认退出</button>
      `,
      onMount: (modal, close) => {
        modal.querySelector('[data-cancel]').onclick = close;
        modal.querySelector('[data-confirm-logout]').onclick = async () => {
          close();
          await logoutAccount(aid);
        };
      },
    });
  }

  function confirmLogoutOthers() {
    const keepId = state.selectedId;
    const targets = state.accounts.filter((a) => isLoggedAccount(a) && a.id !== keepId);
    if (!targets.length) return;
    openModal({
      title: `确认退出其余 ${targets.length} 个已登录账号？`,
      bodyHtml: `<div style="font-size:12.5px;color:var(--text-2);line-height:1.65">
        仅保留当前正在使用的账号在线，其余 <b>${targets.length}</b> 个已登录账号将安全退出为待登录（保留凭据/指纹/代理）。
      </div>`,
      footHtml: `
        <button type="button" class="ws-btn-ghost" data-cancel>取消</button>
        <button type="button" class="ws-btn-danger" data-confirm-others>确认退出其余 ${targets.length} 个</button>
      `,
      onMount: (modal, close) => {
        modal.querySelector('[data-cancel]').onclick = close;
        modal.querySelector('[data-confirm-others]').onclick = async () => {
          close();
          await logoutOtherAccounts();
        };
      },
    });
  }

  /* ===== 一键退出登录 & 防过度登录护盾 & 工作台原地无感自动登录 ===== */
  async function logoutAccount(aid, { silent = false } = {}) {
    if (!aid || state.loggingOutIds.has(aid)) return false;
    const acc = state.accounts.find((a) => a.id === aid);
    const name = (acc && (acc.email || acc.label)) || aid;
    state.loggingOutIds.add(aid);
    renderList();
    try {
      await api(`/admin/accounts/${encodeURIComponent(aid)}/logout`, { method: 'POST' });
      postDesktop('logoutAccountSession', { account_id: aid, title: name });
      await loadAccounts({ autoSelect: false, silent: true });
      if (!silent) showToast(`✓ 已退出 ${name}（沙盒已清空，转为待登录）`, 'ok');
      return true;
    } catch (e) {
      if (!silent) showToast('退出失败：' + e.message, 'bad');
      return false;
    } finally {
      state.loggingOutIds.delete(aid);
      renderList();
    }
  }

  async function enforceOnlineLimit(keepAid, customLimit = null) {
    const limit = customLimit !== null ? customLimit : state.onlineLimit;
    if (!limit || limit <= 0) return 0;
    const others = state.accounts
      .filter((a) => isLoggedAccount(a) && a.id !== keepAid)
      .sort((a, b) => Number(a.last_used || a.synced_at || 0) - Number(b.last_used || b.synced_at || 0));
    const maxOthers = Math.max(0, limit - 1);
    if (others.length <= maxOthers) return 0;
    const toLogout = others.slice(0, others.length - maxOthers);
    let retired = 0;
    for (const oldAcc of toLogout) {
      const ok = await logoutAccount(oldAcc.id, { silent: true });
      if (ok) retired += 1;
    }
    return retired;
  }

  async function logoutOtherAccounts() {
    const logged = state.accounts.filter(isLoggedAccount);
    if (logged.length <= 1) return;
    const keep = logged.find((a) => a.id === state.selectedId) || logged[0];
    const targets = logged.filter((a) => a.id !== keep.id);
    showToast(`正在退出其余 ${targets.length} 个在线账号…`);
    let retired = 0;
    for (const acc of targets) {
      const ok = await logoutAccount(acc.id, { silent: true });
      if (ok) retired += 1;
    }
    await loadAccounts({ autoSelect: false, silent: true });
    const keepName = keep.email || keep.label || keep.id;
    showToast(`✓ 已安全退出 ${retired} 个旧号，当前仅保留 ${keepName}`, 'ok');
  }

  function openOnlineLimitModal() {
    const cur = state.onlineLimit;
    const presets = [
      { v: 0, label: '不限制' },
      { v: 1, label: '1 个' },
      { v: 3, label: '3 个' },
      { v: 5, label: '5 个' },
      { v: 10, label: '10 个' },
    ];
    openModal({
      title: '自定义同时在线账号数量',
      bodyHtml: `
        <div style="font-size:11.5px;color:#4b5563;line-height:1.55">
          控制自动登录新号后允许同时保持在线的账号数量：<br>
          • <b>0（不限制）</b>：不自动退出任何旧号，可同时登录任意多号随时秒切；<br>
          • <b>自定义数字 N</b>：自动登录新号成功后，若在线数超过 N，自动将最久未用的多余旧号安全退出。
        </div>
        <div class="ws-preset-row" id="wsLimPresets">
          ${presets.map((p) => `<button type="button" class="ws-preset-chip ${cur === p.v ? 'on' : ''}" data-lim="${p.v}">${p.label}</button>`).join('')}
        </div>
        <div class="ws-field">
          <label>自定义上限数量（0 表示不限制）</label>
          <input type="number" id="wsLimInput" min="0" max="500" step="1" value="${cur}" placeholder="0">
        </div>`,
      footHtml: `
        <button type="button" class="ws-btn-ghost" data-cancel>取消</button>
        <button type="button" class="ws-add-btn" data-save>保存设置</button>`,
      onMount(modal, close) {
        const inp = modal.querySelector('#wsLimInput');
        const presetBox = modal.querySelector('#wsLimPresets');
        const syncChips = (v) => {
          presetBox.querySelectorAll('.ws-preset-chip').forEach((b) => {
            b.classList.toggle('on', Number(b.dataset.lim) === v);
          });
        };
        presetBox.onclick = (ev) => {
          const btn = ev.target.closest('button[data-lim]');
          if (!btn) return;
          const v = Number(btn.dataset.lim);
          inp.value = String(v);
          syncChips(v);
        };
        inp.oninput = () => syncChips(Math.floor(Number(inp.value || 0)));
        modal.querySelector('[data-cancel]').onclick = close;
        const save = () => {
          const n = Math.max(0, Math.min(500, Math.floor(Number(inp.value || 0))));
          state.onlineLimit = Number.isFinite(n) ? n : 0;
          localStorage.setItem(ONLINE_LIMIT_KEY, String(state.onlineLimit));
          renderGuardBar();
          close();
          if (state.onlineLimit === 0) showToast('✓ 已设为不限制同时在线数量（不自动退旧号）', 'ok');
          else showToast(`✓ 已设置同时在线上限为 ${state.onlineLimit} 个账号`, 'ok');
        };
        modal.querySelector('[data-save]').onclick = save;
        inp.onkeydown = (e) => { if (e.key === 'Enter') save(); };
      },
    });
  }

  function clearActiveLogin() {
    if (state.activeLogin && state.activeLogin.timer) {
      clearTimeout(state.activeLogin.timer);
    }
    state.activeLogin = null;
    state.startingLogin = false;
    renderAutoLoginBanner();
    renderList();
  }

  function syncAutoLoginModalDom() {
    const al = state.activeLogin;
    const modal = $('wsModal');
    if (!al || $('wsModalMask').hidden || !modal || modal.dataset.alJob !== al.jobId) return;
    const stEl = modal.querySelector('#wsAlModalStage');
    const barEl = modal.querySelector('#wsAlModalBar');
    const hintEl = modal.querySelector('#wsAlModalHint');
    const codeBox = modal.querySelector('#wsAlCodeBox');
    const codeInp = modal.querySelector('#wsAlCodeInput');
    if (stEl) stEl.textContent = al.stage || '执行中…';
    if (barEl) barEl.style.width = `${Math.max(8, Math.min(100, Number(al.progress || 10)))}%`;
    if (hintEl) {
      hintEl.hidden = !al.pageHint;
      if (al.pageHint) hintEl.textContent = '页面提示：' + al.pageHint;
    }
    if (codeBox) {
      const needCode = al.status === 'waiting_code';
      const wasHidden = codeBox.hidden;
      codeBox.hidden = !needCode;
      if (needCode && wasHidden && codeInp) setTimeout(() => codeInp.focus(), 60);
    }
  }

  function openAutoLoginDetailModal() {
    const al = state.activeLogin;
    if (!al) return;
    const isWait = al.status === 'waiting_code';
    openModal({
      title: isWait ? '请输入 6 位邮箱验证码' : `自动登录：${al.label}`,
      bodyHtml: `
        <div style="font-size:11.5px;color:#4b5563;line-height:1.5">
          目标账号：<b>${esc(al.label)}</b>${al.modeLabel ? ` · <span style="color:#2563eb">${esc(al.modeLabel)}</span>` : ''}
        </div>
        <div id="wsAlModalStage" style="font-size:11.5px;color:#334155">${esc(al.stage || '正在自动登录…')}</div>
        <div class="ws-al-bar" style="height:5px"><div class="ws-al-fill" id="wsAlModalBar" style="width:${Math.max(8, Math.min(100, Number(al.progress || 10)))}%"></div></div>
        <div id="wsAlCodeBox" class="ws-field" ${isWait ? '' : 'hidden'}>
          <label>✉️ 请输入邮箱收到的 6 位验证码</label>
          <div class="ws-al-code-row">
            <input type="text" id="wsAlCodeInput" placeholder="123456" autocomplete="one-time-code" inputmode="numeric">
            <button type="button" class="ws-add-btn" id="wsAlCodeSubmit">提交</button>
          </div>
        </div>
        <div id="wsAlModalHint" style="font-size:11px;color:#64748b" ${al.pageHint ? '' : 'hidden'}>${al.pageHint ? '页面提示：' + esc(al.pageHint) : ''}</div>
        <div style="font-size:11px;color:#64748b">提示：关闭此窗口不会中断登录，右侧可继续正常使用当前账号；登录完成后将自动无感切入。</div>`,
      footHtml: '<button type="button" class="ws-add-btn" data-ok>后台继续</button>',
      onMount(modal, close) {
        modal.dataset.alJob = al.jobId;
        modal.querySelector('[data-ok]').onclick = close;
        const inp = modal.querySelector('#wsAlCodeInput');
        const btn = modal.querySelector('#wsAlCodeSubmit');
        const submitCode = async () => {
          const code = (inp && inp.value || '').trim();
          if (!code) return showToast('请先输入 6 位验证码', 'bad');
          if (btn) btn.disabled = true;
          try {
            await api(`/admin/auto-login/${encodeURIComponent(al.jobId)}/code`, {
              method: 'POST',
              body: JSON.stringify({ code }),
            });
            if (inp) inp.value = '';
            const box = modal.querySelector('#wsAlCodeBox');
            if (box) box.hidden = true;
            showToast('✓ 验证码已提交，正在完成自动登录…', 'ok');
          } catch (e) {
            showToast('提交失败：' + e.message, 'bad');
          } finally {
            if (btn) btn.disabled = false;
          }
        };
        if (btn) btn.onclick = submitCode;
        if (inp) {
          inp.onkeydown = (e) => { if (e.key === 'Enter') submitCode(); };
          if (isWait) setTimeout(() => inp.focus(), 60);
        }
      },
    });
  }

  function openAutoLoginFailureModal(aid, label, errMsg, prevMode) {
    const altMode = prevMode === 'password' ? 'otp' : 'password';
    const altLabel = prevMode === 'password' ? '改用验证码模式重试' : '改用密码模式重试';
    openModal({
      title: '自动登录未完成',
      bodyHtml: `
        <div style="font-size:12px;color:#334155;line-height:1.6">
          账号：<b>${esc(label)}</b><br>
          <span style="color:#dc2626">${esc(errMsg || '登录失败')}</span><br>
          <span style="color:#64748b;font-size:11px">原有在线账号未受影响，可直接切换登录方式重试或在右侧手动登录。</span>
        </div>`,
      footHtml: `
        <button type="button" class="ws-btn-ghost" data-cancel>关闭</button>
        <button type="button" class="ws-btn-ghost" data-alt>${esc(altLabel)}</button>
        <button type="button" class="ws-add-btn" data-retry>重试</button>`,
      onMount(modal, close) {
        modal.querySelector('[data-cancel]').onclick = close;
        modal.querySelector('[data-alt]').onclick = () => {
          close();
          startAutoLogin(aid, { mode: altMode, force: true });
        };
        modal.querySelector('[data-retry]').onclick = () => {
          close();
          startAutoLogin(aid, { mode: prevMode || 'auto', force: true });
        };
      },
    });
  }

  async function startAutoLogin(aid, { mode = 'auto', force = false, forceSolo = false } = {}) {
    const acc = state.accounts.find((a) => a.id === aid);
    if (!acc) return;
    const label = acc.email || acc.label || aid;

    // 防重复/防并发：同步飞行期锁 + 单并发硬锁，防止双击触发双次后台登录
    if (state.startingLogin) {
      showToast('正在启动自动登录，请稍候…');
      return;
    }
    if (state.activeLogin) {
      if (state.activeLogin.accountId === aid) {
        openAutoLoginDetailModal();
      } else {
        showToast(`正在自动登录 ${state.activeLogin.label}，请稍候再切下一号（防同 IP 并发风控）`, 'bad');
      }
      return;
    }

    // 防过度登录：已在线且健康的账号直接 0ms 秒切，绝不重复触发登录
    if (!force && isLoggedAccount(acc) && acc.ok !== false) {
      selectAccount(aid, { forceNotify: true });
      showToast('该账号已在线，已直接无感切换（无需重复登录）', 'ok');
      return;
    }

    if (!acc.email) {
      showToast('该账号未填写邮箱，请先编辑补全或直接在右侧登录', 'bad');
      return;
    }

    state.startingLogin = true;
    showToast(`正在后台无头自动登录 ${label}…`);
    try {
      const job = await api(`/admin/accounts/${encodeURIComponent(aid)}/auto-login`, {
        method: 'POST',
        body: JSON.stringify({ mode }),
      });
      const al = {
        jobId: job.job_id,
        accountId: aid,
        label,
        mode: job.mode || mode,
        modeLabel: job.mode_label || '',
        status: job.status || 'running',
        stage: job.stage || '准备启动隔离无头浏览器…',
        progress: Number(job.progress || 10),
        pageHint: '',
        forceSolo: Boolean(forceSolo),
        promptedCode: false,
        timer: null,
        inFlight: false,
      };
      state.activeLogin = al;
      state.startingLogin = false;
      renderAutoLoginBanner();
      renderList();

      let pollErrCount = 0;
      const poll = async () => {
        if (!state.activeLogin || state.activeLogin.jobId !== al.jobId || al.inFlight) return;
        al.inFlight = true;
        try {
          const j = await api(`/admin/auto-login/${encodeURIComponent(al.jobId)}`);
          if (!state.activeLogin || state.activeLogin.jobId !== al.jobId) return;
          pollErrCount = 0;
          al.status = j.status || 'running';
          al.stage = j.stage || al.stage;
          al.progress = Number(j.progress || al.progress || 15);
          al.pageHint = j.page_hint || '';
          renderAutoLoginBanner();
          renderList();
          syncAutoLoginModalDom();

          if (al.status === 'waiting_code' && !al.promptedCode) {
            al.promptedCode = true;
            openAutoLoginDetailModal();
          }

          if (al.status === 'succeeded') {
            const wasModalJob = $('wsModal') && $('wsModal').dataset.alJob === al.jobId;
            clearActiveLogin();
            if (wasModalJob) $('wsModalMask').hidden = true;

            await loadAccounts({ autoSelect: false, silent: true });
            const effectiveLimit = al.forceSolo ? 1 : state.onlineLimit;
            const retired = await enforceOnlineLimit(aid, effectiveLimit);
            await loadAccounts({ autoSelect: false, silent: true });
            selectAccount(aid, { forceNotify: true, forceRefresh: true });
            if (retired > 0) {
              const curLogged = state.accounts.filter(isLoggedAccount).length;
              showToast(`✓ 已无感切入 ${label}，自动退出 ${retired} 个旧号（当前 ${curLogged} 号在线）`, 'ok');
            } else {
              showToast(`✓ ${label} 自动登录成功，已无感切入`, 'ok');
            }
            return;
          } else if (al.status === 'failed' || al.status === 'partial') {
            const errMsg = j.error || j.stage || '自动登录失败';
            const prevMode = al.mode;
            const wasModalJob = $('wsModal') && $('wsModal').dataset.alJob === al.jobId;
            clearActiveLogin();
            if (wasModalJob) $('wsModalMask').hidden = true;
            showToast(`自动登录失败：${errMsg}`, 'bad');
            openAutoLoginFailureModal(aid, label, errMsg, prevMode);
            return;
          }
        } catch (e) {
          pollErrCount += 1;
          const msg = String((e && e.message) || '');
          if (msg.includes('不存在') || msg.includes('404') || pollErrCount >= 5) {
            clearActiveLogin();
            showToast('自动登录任务已中断（服务可能已重启），请重新点击登录', 'bad');
            return;
          }
        } finally {
          al.inFlight = false;
        }
        if (state.activeLogin && state.activeLogin.jobId === al.jobId) {
          al.timer = setTimeout(poll, 1500);
        }
      };

      al.timer = setTimeout(poll, 700);
    } catch (e) {
      state.startingLogin = false;
      showToast('无法启动自动登录：' + e.message, 'bad');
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
    const logged = isLoggedAccount(acc);
    const menu = $('wsCtxMenu');
    const authItems = (!logged || acc.ok === false)
      ? `<button type="button" class="ws-ctx-item" data-act="autologin">⚡ 无头自动登录并切入</button>
         <button type="button" class="ws-ctx-item" data-act="autologin-solo">🔄 退旧登新（仅留此号）</button>`
      : `<button type="button" class="ws-ctx-item danger" data-act="logout">🚪 退出登录（转为待登录）</button>
         <button type="button" class="ws-ctx-item" data-act="quota">⚡ 纯 HTTP 刷新额度</button>
         <button type="button" class="ws-ctx-item" data-act="reload">↻ 重载当前右侧网页</button>
         <button type="button" class="ws-ctx-item" data-act="autologin-force">🔁 强制重新自动登录</button>`;
    menu.innerHTML = `
      ${authItems}
      <div class="ws-ctx-sep"></div>
      <button type="button" class="ws-ctx-item" data-act="fp">🛡 查看独立指纹与代理</button>
      <button type="button" class="ws-ctx-item" data-act="chrome">🌐 用独立 Chrome 打开</button>
      <div class="ws-ctx-sep"></div>
      <button type="button" class="ws-ctx-item" data-act="edit">✏️ 编辑名称与备注</button>
      <button type="button" class="ws-ctx-item danger" data-act="remove">🗑 彻底删除账号</button>`;
    menu.hidden = false;
    const mw = menu.offsetWidth || 192;
    const mh = menu.offsetHeight || 260;
    const left = Math.min(window.innerWidth - mw - 8, Math.max(8, x));
    const top = Math.min(window.innerHeight - mh - 8, Math.max(8, y));
    menu.style.left = `${left}px`;
    menu.style.top = `${top}px`;

    menu.onclick = (ev) => {
      const btn = ev.target.closest('button[data-act]');
      if (!btn) return;
      hideCtxMenu();
      const act = btn.dataset.act;
      if (act === 'autologin') startAutoLogin(aid);
      else if (act === 'autologin-solo') startAutoLogin(aid, { forceSolo: true });
      else if (act === 'autologin-force') startAutoLogin(aid, { force: true });
      else if (act === 'logout') confirmLogoutAccount(aid);
      else if (act === 'quota') refreshSingleQuota(aid);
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

  let _wsModalSeq = 0;

  /* ===== 弹窗：新增 / 编辑 / 退出删除 / 纯只读独立指纹核验 ===== */
  function openModal({ title, bodyHtml, footHtml, onMount }) {
    hideCtxMenu();
    const seq = ++_wsModalSeq;
    $('wsModal').dataset.seq = String(seq);
    delete $('wsModal').dataset.alJob;
    $('wsModalTitle').textContent = title;
    $('wsModalBody').innerHTML = bodyHtml;
    $('wsModalFoot').innerHTML = footHtml;
    $('wsModalMask').hidden = false;
    const close = () => {
      $('wsModalMask').hidden = true;
      _wsModalSeq += 1;
    };
    $('wsModalClose').onclick = close;
    $('wsModalMask').onclick = (e) => { if (e.target === $('wsModalMask')) close(); };
    if (onMount) onMount($('wsModal'), close);
    return seq;
  }

  async function openFingerprintModal(aid) {
    const targetId = aid || state.selectedId;
    if (!targetId) return showToast('请先选择一个账号');
    const acc = state.accounts.find((a) => a.id === targetId);
    const title = acc ? (acc.email || acc.label || targetId) : targetId;
    const modalSeq = openModal({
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
      if (_wsModalSeq !== modalSeq || $('wsModalMask').hidden) return;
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
      if (_wsModalSeq !== modalSeq || $('wsModalMask').hidden) return;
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
          close();
          await logoutAccount(aid);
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
  if ($('btnOnlineGuard')) $('btnOnlineGuard').onclick = openOnlineLimitModal;
  if ($('btnGuardQuickLogout')) {
    $('btnGuardQuickLogout').onclick = () => {
      const act = $('btnGuardQuickLogout').dataset.act;
      if (act === 'others') confirmLogoutOthers();
      else if (act === 'current' && state.selectedId) confirmLogoutAccount(state.selectedId);
    };
  }
  if ($('wsAlAction')) $('wsAlAction').onclick = openAutoLoginDetailModal;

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
      if (op === 'autologin') startAutoLogin(aid);
      else if (op === 'autologin-view') openAutoLoginDetailModal();
      else if (op === 'logout') confirmLogoutAccount(aid);
      else if (op === 'chrome') openIndependentChrome(aid);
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
