/* ============================================
   Core - 工具函数、API、Toast、Modal、快速登录弹窗
   ============================================ */

const KEY_STORE = 'muse_hub_key';
const THEME_STORE = 'muse_hub_theme';
const COLOR_STORE = 'muse_hub_color';

const $ = (id) => document.getElementById(id);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

const ACCOUNT_COLORS = [
  { id: '', label: '默认', hex: '#94a3b8' },
  { id: '#3b82f6', label: '蓝', hex: '#3b82f6' },
  { id: '#8b5cf6', label: '紫', hex: '#8b5cf6' },
  { id: '#10b981', label: '绿', hex: '#10b981' },
  { id: '#f59e0b', label: '橙', hex: '#f59e0b' },
  { id: '#ef4444', label: '红', hex: '#ef4444' },
  { id: '#ec4899', label: '粉', hex: '#ec4899' },
];

/* ===== 状态 ===== */
const State = {
  key: localStorage.getItem(KEY_STORE) || '',
  authOK: null,
  accounts: [],
  stats: {},
  activeId: null,
  openBrowsers: {},
  guiAvailable: true,
  legacySources: [],
  conservativeMode: true,
  page: 'dashboard',
  filter: 'all',
  lastStatusRefreshAt: 0,
};

function debounce(fn, wait = 120) {
  let timer = null;
  return function (...args) {
    clearTimeout(timer);
    timer = setTimeout(() => fn.apply(this, args), wait);
  };
}

const _API_ETAG_CACHE = new Map();

/* ===== Toast ===== */
function toast(msg, kind = '') {
  const d = document.createElement('div');
  d.className = 'toast ' + kind;
  d.textContent = msg;
  $('toasts').appendChild(d);
  setTimeout(() => {
    d.style.transition = 'opacity .3s, transform .3s';
    d.style.opacity = '0';
    d.style.transform = 'translateX(30px)';
  }, 3400);
  setTimeout(() => d.remove(), 3800);
}

/* ===== API ===== */
const SAFE_RETRY_POST_RE = /^\/admin\/(accounts\/[^/]+\/(browser\/(sync|open|close)|quota|session-check|proxy)|sync\/remote|proxy\/test|quota\/refresh-all|browsers\/(open-best|close-all)|antiban|settings)/;

async function api(path, opts = {}) {
  const headers = { ...(opts.headers || {}) };
  if (opts.body !== undefined && !(opts.body instanceof FormData)) {
    headers['Content-Type'] = 'application/json';
  }
  if (State.key) headers['Authorization'] = 'Bearer ' + State.key;

  const method = String(opts.method || 'GET').toUpperCase();
  const attempt = Number(opts._attempt || 0);
  const canRetry = (method === 'GET' || (method === 'POST' && SAFE_RETRY_POST_RE.test(String(path)))) && attempt < 2;
  const cacheKey = method === 'GET' ? `${State.key ? State.key.slice(-8) : ''}:${path}` : '';
  const cachedEntry = cacheKey ? _API_ETAG_CACHE.get(cacheKey) : null;
  if (cachedEntry && cachedEntry.etag && !headers['If-None-Match']) {
    headers['If-None-Match'] = cachedEntry.etag;
  }
  const fetchOpts = { ...opts, headers, cache: 'no-store' };
  delete fetchOpts._attempt;
  delete fetchOpts._retried;

  let r;
  try {
    r = await fetch(path, fetchOpts);
  } catch (netErr) {
    if (canRetry) {
      await new Promise(res => setTimeout(res, 220 * (attempt + 1)));
      return api(path, { ...opts, _attempt: attempt + 1 });
    }
    const rawMsg = String((netErr && netErr.message) || netErr || '');
    if (/load failed|failed to fetch|networkerror|fetch/i.test(rawMsg)) {
      let backendAlive = false;
      try {
        const probe = await fetch('/healthz', { cache: 'no-store' });
        backendAlive = probe.ok;
      } catch (_) { /* 后台确实不可达 */ }
      if (backendAlive) {
        throw new Error('本地长连接被重置，请再试一次（后台服务运行正常）');
      }
      throw new Error('无法连接 Muse Hub 后台服务（请确认服务运行中，桌面端可按 ⌘R 自动拉起）');
    }
    throw new Error(rawMsg || '网络连接失败，请稍后重试');
  }
  if (r.status === 304 && cachedEntry) {
    State.authOK = true;
    return cachedEntry.data;
  }
  const txt = await r.text();
  let data = null;
  try { data = JSON.parse(txt); } catch (e) { /* 非 JSON */ }

  if (r.status === 401) {
    State.authOK = false;
    _API_ETAG_CACHE.clear();
    throw new Error('API Key 无效或未输入');
  }
  State.authOK = true;

  if (!r.ok) {
    let msg = '';
    if (data) {
      if (typeof data.detail === 'string') msg = data.detail;
      else if (typeof data.message === 'string') msg = data.message;
      else if (data.error) {
        msg = typeof data.error === 'string' ? data.error : (data.error.message || JSON.stringify(data.error));
      }
    }
    const hints = {
      400: '请求参数有误',
      403: '服务器拒绝了请求',
      404: '接口不存在',
      409: '账号当前正忙，请稍后再试',
      413: '内容过大',
      429: '请求过于频繁 (HTTP 429)，请稍后重试',
      500: '服务端内部错误 (HTTP 500)，请查看服务日志',
      502: '服务返回网关错误 (HTTP 502)，请稍后重试',
      503: '服务暂时不可用 (HTTP 503)，请稍后重试',
      504: '网关超时 (HTTP 504)',
    };
    throw new Error(msg || hints[r.status] || ('HTTP ' + r.status));
  }
  if (cacheKey) {
    const etag = r.headers.get('ETag');
    if (etag && data !== null) {
      if (_API_ETAG_CACHE.size > 32) _API_ETAG_CACHE.clear();
      _API_ETAG_CACHE.set(cacheKey, { etag, data });
    }
  } else if (method !== 'GET') {
    _API_ETAG_CACHE.clear();
  }
  return data;
}

/* ===== 格式化 ===== */
function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, c =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

function escJsAttr(s) {
  return esc(JSON.stringify(String(s == null ? '' : s)).replace(/\u2028/g, '\\u2028').replace(/\u2029/g, '\\u2029'));
}

/** 仅放行 http/https URL，阻断 javascript:/data: 协议 XSS 注入 */
function safeHttpUrl(raw) {
  const s = String(raw || '').trim();
  if (!s) return '';
  try {
    const u = new URL(s);
    if (u.protocol === 'http:' || u.protocol === 'https:') return u.href;
  } catch (e) {}
  return '';
}

/** 兼容 Safari / macOS WKWebView 的 Blob 文件下载（延迟释放 ObjectURL） */
function downloadBlob(blob, filename) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename || 'download';
  a.style.display = 'none';
  document.body.appendChild(a);
  a.click();
  setTimeout(() => {
    a.remove();
    URL.revokeObjectURL(url);
  }, 10000);
}

/** 通知桌面端同步清理对应账号的工作台沙盒会话 */
function notifyDesktopAccountSession(action, accountIds) {
  const bridge = window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.museDesktop;
  if (!bridge) return;
  const list = Array.isArray(accountIds) ? accountIds : [accountIds];
  list.filter(Boolean).forEach(aid => {
    try { bridge.postMessage({ action, account_id: String(aid) }); } catch (e) {}
  });
}

function fmtTime(ts) {
  if (!ts) return '—';
  const d = new Date(ts * 1000);
  const p = n => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function ago(ts) {
  if (!ts) return '从未';
  const s = Math.max(0, Math.floor(Date.now() / 1000) - ts);
  if (s < 60) return s + ' 秒前';
  if (s < 3600) return Math.floor(s / 60) + ' 分钟前';
  if (s < 86400) return Math.floor(s / 3600) + ' 小时前';
  return Math.floor(s / 86400) + ' 天前';
}

function fmtBytes(n) {
  if (!n && n !== 0) return '—';
  if (n < 1024) return n + ' B';
  if (n < 1048576) return (n / 1024).toFixed(1) + ' KB';
  return (n / 1048576).toFixed(2) + ' MB';
}

function reloadActiveViews() {
  if (State.page === 'dashboard' && typeof Dashboard !== 'undefined') Dashboard.load();
  else if (State.page === 'accounts' && typeof Accounts !== 'undefined') Accounts.load();
  else if (typeof Dashboard !== 'undefined') Dashboard.load();
}

/* ===== Modal ===== */
function openModal({ title, body, footer, wide = false, onMount, onClose }) {
  const root = $('modalRoot');
  const overlay = document.createElement('div');
  overlay.className = 'modal-overlay';
  overlay.innerHTML = `
    <div class="modal ${wide ? 'wide' : ''}">
      <div class="modal-head">
        <div class="modal-title">${esc(title)}</div>
        <button class="modal-close" data-close>
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>
        </button>
      </div>
      <div class="modal-body">${body}</div>
      ${footer ? `<div class="modal-foot">${footer}</div>` : ''}
    </div>`;
  root.appendChild(overlay);

  let closed = false;
  const close = () => {
    if (closed) return;
    closed = true;
    overlay.remove();
    document.removeEventListener('keydown', onEsc);
    if (typeof onClose === 'function') {
      try { onClose(overlay); } catch (e) {}
    }
  };
  const onEsc = (e) => {
    if (e.key !== 'Escape') return;
    const overlays = document.querySelectorAll('.modal-overlay');
    if (overlays.length && overlays[overlays.length - 1] !== overlay) return;
    close();
  };
  overlay.querySelector('[data-close]').onclick = close;
  overlay.onclick = (e) => { if (e.target === overlay) close(); };
  document.addEventListener('keydown', onEsc);

  if (onMount) onMount(overlay, close);
  return { overlay, close };
}

function confirmDialog(msg, { title = '确认', danger = false } = {}) {
  return new Promise((resolve) => {
    let settled = false;
    const finish = (val) => {
      if (settled) return;
      settled = true;
      resolve(val);
    };
    openModal({
      title,
      body: `<div class="hint" style="font-size:13.5px;white-space:pre-line">${esc(msg)}</div>`,
      footer: `
        <button class="btn-ghost" data-no>取消</button>
        <button class="${danger ? 'btn-danger' : 'btn-primary'}" data-yes>确定</button>`,
      onMount(overlay, closeFn) {
        overlay.querySelector('[data-no]').onclick = () => { finish(false); closeFn(); };
        overlay.querySelector('[data-yes]').onclick = () => { finish(true); closeFn(); };
      },
      onClose() { finish(false); },
    });
  });
}

/* ===== 快速登录弹窗（新增 & 重登通用） ===== */
const QuickLogin = {
  open({ accountId = null, label = '', remark = '', color = '' } = {}) {
    const isRelogin = Boolean(accountId);
    let selectedColor = color || '';
    let activeLoginId = null;
    let pollTimer = null;

    openModal({
      title: isRelogin ? `重新登录：${label || accountId}` : 'Chrome 一键快速登录',
      wide: true,
      body: `
        <div class="hint mb-3">
          会为该账号启动<b>专属物理隔离 Chrome 窗口</b>（独立 Profile 存储 + 固定设备指纹 + 禁 WebRTC 泄露 + 禁钥匙串串号）；登录成功后自动捕获含 <code>HttpOnly</code> 的登录凭证并保存。
        </div>
        <div id="qlCredBar" class="preview-item mb-3" hidden></div>
        <div class="form-row">
          <div class="form-group">
            <label>账号名称</label>
            <input type="text" id="qlLabel" value="${esc(label)}" placeholder="例如：主力小号 / 测试2号">
          </div>
          <div class="form-group">
            <label>备注说明（可选）</label>
            <input type="text" id="qlRemark" value="${esc(remark)}" placeholder="例如：JP 节点注册">
          </div>
        </div>
        <div class="form-group mt-2">
          <label>卡片色标</label>
          <div class="color-swatches" id="qlSwatches">
            ${ACCOUNT_COLORS.map(c => `<button type="button" class="color-swatch ${c.id === selectedColor ? 'on' : ''}" data-c="${esc(c.id)}" title="${esc(c.label)}" style="background:${c.hex}"></button>`).join('')}
          </div>
        </div>
        ${!isRelogin ? `
          <div class="form-group mt-2">
            <label>账号独立代理（可选，强烈建议一账号一代理以防关联）</label>
            <input type="text" id="qlProxy" placeholder="socks5://user:pass@host:1080 或 http://host:8080">
          </div>` : ''}
        <div class="form-group mt-2">
          <label style="display:flex;align-items:center;gap:8px;cursor:pointer">
            <input type="checkbox" id="qlKeepOpen" checked style="width:auto">
            <span>登录成功后保留该独立浏览器窗口继续使用（取消勾选则抓号后自动关闭）</span>
          </label>
        </div>
        <div class="ql-stage" id="qlStage" hidden>
          <span class="spinner" id="qlSpin"></span>
          <span id="qlMsg">准备启动…</span>
        </div>`,
      footer: `
        <button class="btn-ghost" data-cancel>关闭</button>
        <button class="btn-primary" id="qlStartBtn">打开 Chrome 登录</button>`,
      onMount(ov, closeFn) {
        const stopPolling = () => {
          if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
        };
        ov.querySelectorAll('#qlSwatches .color-swatch').forEach(btn => {
          btn.onclick = () => {
            selectedColor = btn.dataset.c || '';
            ov.querySelectorAll('#qlSwatches .color-swatch').forEach(b => b.classList.toggle('on', b === btn));
          };
        });

        const cancelBtn = ov.querySelector('[data-cancel]');
        const startBtn = ov.querySelector('#qlStartBtn');
        const stage = ov.querySelector('#qlStage');
        const spin = ov.querySelector('#qlSpin');
        const msgEl = ov.querySelector('#qlMsg');
        const credBar = ov.querySelector('#qlCredBar');

        if (isRelogin && credBar) {
          api(`/admin/accounts/${accountId}/credentials`).then(c => {
            if (!document.body.contains(ov)) return;
            if (!(c.email || c.password || c.totp_secret || c.verify_url)) return;
            credBar.hidden = false;
            credBar.innerHTML = `
              <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
                <div style="font-size:12px">
                  <b>快捷凭据：</b><span class="mono">${esc(c.email || c.label)}</span>
                  ${c.region_hint ? ` <span class="badge warn">${esc(c.region_hint)}节点</span>` : ''}
                  ${c.login_notes ? `<div class="text-muted" style="font-size:11px;margin-top:2px">${esc(c.login_notes)}</div>` : ''}
                </div>
                <div style="display:flex;gap:6px;flex-wrap:wrap">
                  ${c.email ? `<button type="button" class="btn-ghost btn-xs" id="qlCopyEmail">复制邮箱</button>` : ''}
                  ${c.password ? `<button type="button" class="btn-ghost btn-xs" id="qlCopyPass">复制密码</button>` : ''}
                  ${c.totp_secret ? `<button type="button" class="btn-primary btn-xs" id="qlCopyTotp">复制最新 2FA 码</button>` : ''}
                  ${c.verify_url ? `<button type="button" class="btn-primary btn-xs" id="qlFetchOtp">一键收码</button>` : ''}
                  ${safeHttpUrl(c.verify_url) ? `<a class="btn-ghost btn-xs" href="${esc(safeHttpUrl(c.verify_url))}" target="_blank" rel="noopener noreferrer" style="text-decoration:none;display:inline-flex;align-items:center">收码链接 ↗</a>` : ''}
                </div>
              </div>
              <div id="qlAutofillRow" style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-top:8px;padding-top:8px;border-top:1px solid var(--border-light)" hidden>
                <span class="text-muted" style="font-size:11.5px;font-weight:700">⚡ 自动填表到 Chrome：</span>
                ${c.email ? `<button type="button" class="btn-primary btn-xs" data-af="email">填入邮箱</button>` : ''}
                ${c.password ? `<button type="button" class="btn-primary btn-xs" data-af="password">填入密码</button>` : ''}
                ${c.totp_secret ? `<button type="button" class="btn-primary btn-xs" data-af="totp">填入实时 2FA</button>` : ''}
                ${c.verify_url ? `<button type="button" class="btn-primary btn-xs" data-af="otp">收码并填入</button>` : ''}
              </div>
              <div id="qlOtpBox" class="mt-2" hidden></div>`;
            const ce = credBar.querySelector('#qlCopyEmail');
            if (ce) ce.onclick = () => Accounts.copyText(c.email, '邮箱已复制');
            const cp = credBar.querySelector('#qlCopyPass');
            if (cp) cp.onclick = () => Accounts.copyText(c.password, '密码已复制', true);
            const ct = credBar.querySelector('#qlCopyTotp');
            if (ct) ct.onclick = async () => {
              try {
                const t = await api(`/admin/accounts/${accountId}/totp`);
                Accounts.copyText(t.code, `2FA 验证码 ${t.code} 已复制（剩 ${t.remaining}s）`, true);
              } catch (e) { toast('获取 2FA 码失败：' + e.message, 'bad'); }
            };
            credBar.querySelectorAll('[data-af]').forEach(btn => {
              btn.onclick = async () => {
                if (!activeLoginId) return toast('请先点击「打开 Chrome 登录」启动独立窗口', 'warn');
                const field = btn.dataset.af;
                const oldTxt = btn.textContent;
                btn.disabled = true;
                btn.textContent = '填入中…';
                try {
                  const r = await api(`/admin/accounts/quick-login/${activeLoginId}/autofill`, {
                    method: 'POST',
                    body: JSON.stringify({ field }),
                  });
                  toast(`✓ 已自动填入${field === 'email' ? '邮箱' : field === 'password' ? '密码' : ('验证码 ' + (r.code || ''))}并切到 Chrome 窗口`, 'ok');
                } catch (e) {
                  toast('自动填入失败：' + e.message, 'warn');
                } finally {
                  btn.disabled = false;
                  btn.textContent = oldTxt;
                }
              };
            });
            const fo = credBar.querySelector('#qlFetchOtp');
            const otpBox = credBar.querySelector('#qlOtpBox');
            if (fo && otpBox) {
              fo.onclick = async () => {
                fo.disabled = true;
                otpBox.hidden = false;
                otpBox.innerHTML = '<div class="hint" style="margin:0">正在拉取最新验证码…</div>';
                try {
                  const r = await api(`/admin/accounts/${accountId}/fetch-otp`, { method: 'POST' });
                  const btns = (r.codes || []).map(code =>
                    `<button type="button" class="btn-primary btn-xs mono" onclick="Accounts.copyText(${escJsAttr(code)},${escJsAttr('验证码 ' + code + ' 已复制')})">复制 ${esc(code)}</button>`
                  ).join(' ');
                  otpBox.innerHTML = `<div class="vault-otp-box"><div>${btns || '<span class="badge warn">暂未识别出 6 位数字</span>'}</div><div class="mono text-muted" style="font-size:11px;word-break:break-all">${esc((r.preview || '').slice(0, 240))}</div></div>`;
                  if (r.primary_code) Accounts.copyText(r.primary_code, `已自动复制验证码 ${r.primary_code}`);
                } catch (e) {
                  otpBox.innerHTML = `<div class="hint" style="margin:0;color:var(--danger)">拉取失败：${esc(e.message)}</div>`;
                } finally {
                  fo.disabled = false;
                }
              };
            }
          }).catch(() => {});
        }

        cancelBtn.onclick = () => closeFn();

        startBtn.onclick = async () => {
          const keepOpenEl = ov.querySelector('#qlKeepOpen');
          const payload = {
            label: ov.querySelector('#qlLabel').value.trim(),
            remark: ov.querySelector('#qlRemark').value.trim(),
            color: selectedColor,
            account_id: accountId || null,
            auto_close: keepOpenEl ? !keepOpenEl.checked : false,
            reset_cookies: true,
          };
          const proxyInput = ov.querySelector('#qlProxy');
          if (proxyInput && proxyInput.value.trim()) {
            payload.proxy = { server: proxyInput.value.trim() };
          }
          startBtn.disabled = true;
          stage.hidden = false;
          spin.hidden = false;
          msgEl.textContent = '正在拉起独立 Chrome 窗口…';

          let modalClosed = false;
          ov._qlMarkClosed = () => { modalClosed = true; };
          try {
            const started = await api('/admin/accounts/quick-login/start', {
              method: 'POST',
              body: JSON.stringify(payload),
            });
            if (modalClosed || !document.body.contains(ov)) {
              if (started && started.login_id) {
                api(`/admin/accounts/quick-login/${started.login_id}/cancel`, { method: 'POST' }).catch(() => {});
              }
              return;
            }
            activeLoginId = started.login_id;
            const afRow = ov.querySelector('#qlAutofillRow');
            if (afRow) afRow.hidden = false;
            msgEl.textContent = started.message || '请在打开的 Chrome 窗口内登录 muse.ai…';

            let pollInFlight = false;
            pollTimer = setInterval(async () => {
              if (modalClosed || !document.body.contains(ov)) { stopPolling(); return; }
              if (pollInFlight || !activeLoginId) return;
              pollInFlight = true;
              try {
                const st = await api(`/admin/accounts/quick-login/${activeLoginId}`);
                if (modalClosed || !document.body.contains(ov)) { stopPolling(); return; }
                msgEl.textContent = st.message || st.status;
                if (st.status === 'succeeded') {
                  stopPolling();
                  spin.hidden = true;
                  activeLoginId = null;
                  toast(`✓ ${st.message || '快速登录成功'}`, 'ok');
                  closeFn();
                  reloadActiveViews();
                } else if (['cancelled', 'timeout', 'error'].includes(st.status)) {
                  stopPolling();
                  spin.hidden = true;
                  activeLoginId = null;
                  startBtn.disabled = false;
                  toast(st.message || '未完成登录', st.status === 'error' ? 'bad' : 'warn');
                }
              } catch (e) {
                stopPolling();
                spin.hidden = true;
                startBtn.disabled = false;
              } finally {
                pollInFlight = false;
              }
            }, 1500);
          } catch (e) {
            if (modalClosed) return;
            spin.hidden = true;
            msgEl.textContent = '启动失败：' + e.message;
            startBtn.disabled = false;
            toast('启动失败：' + e.message, 'bad');
          }
        };
      },
      onClose(ov) {
        if (ov && typeof ov._qlMarkClosed === 'function') ov._qlMarkClosed();
        if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
        if (activeLoginId) {
          const lid = activeLoginId;
          activeLoginId = null;
          api(`/admin/accounts/quick-login/${lid}/cancel`, { method: 'POST' }).catch(() => {});
        }
      },
    });
  },
};

/* ===== 主题 ===== */
function applyTheme(mode, color) {
  document.documentElement.setAttribute('data-theme', mode);
  if (color) document.documentElement.setAttribute('data-theme-color', color);
  else document.documentElement.removeAttribute('data-theme-color');
  localStorage.setItem(THEME_STORE, mode);
  localStorage.setItem(COLOR_STORE, color || '');
  try {
    if (window.webkit?.messageHandlers?.museIPad) {
      window.webkit.messageHandlers.museIPad.postMessage({ action: 'themeChanged', theme: mode });
    }
  } catch (_) {}
}

function initTheme() {
  const mode = localStorage.getItem(THEME_STORE) ||
    (window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light');
  const color = localStorage.getItem(COLOR_STORE) || '';
  applyTheme(mode, color);
}

function toggleTheme() {
  const cur = document.documentElement.getAttribute('data-theme');
  applyTheme(cur === 'dark' ? 'light' : 'dark', document.documentElement.getAttribute('data-theme-color'));
}

/* ===== 路由 ===== */
function goPage(name) {
  if (State.page === 'tasks' && name !== 'tasks' && typeof Tasks !== 'undefined') {
    Tasks.stopPolling();
  }
  if (State.page === 'canvas' && name !== 'canvas' && typeof Canvas !== 'undefined') {
    Canvas.onLeave();
  }
  State.page = name;
  $$('.side-nav-item[data-page]').forEach(b => {
    b.classList.toggle('active', b.dataset.page === name);
  });
  $$('.page').forEach(p => { p.hidden = p.id !== 'page-' + name; });
  const mc = $('mainContent');
  if (mc) mc.scrollTop = 0;

  if (name === 'dashboard') Dashboard.load();
  if (name === 'canvas' && typeof Canvas !== 'undefined') Canvas.load();
  if (name === 'accounts') Accounts.load();
  if (name === 'import' && typeof Import !== 'undefined') Import.onShow();
  if (name === 'tasks') Tasks.load();
  if (name === 'media') Media.load();
  if (name === 'settings') Settings.load();
}

/* ===== 认证 ===== */
function renderAuthGate() {
  const existing = $('authGate');
  if (State.authOK !== false) { if (existing) existing.remove(); return; }
  if (existing) return;

  const gate = document.createElement('div');
  gate.className = 'auth-gate';
  gate.id = 'authGate';
  gate.innerHTML = `
    <div class="auth-card">
      <div class="auth-icon">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/></svg>
      </div>
      <h2>需要管理密钥</h2>
      <p>请输入 .env 里配置的 MUSE2API_KEY（首次启动可在控制台查看）</p>
      <input type="password" id="gateKey" placeholder="m2a_..." autocomplete="off">
      <button class="btn-primary" id="gateBtn">进入</button>
    </div>`;
  document.body.appendChild(gate);

  const submit = () => {
    const v = $('gateKey').value.trim();
    if (!v) return toast('请输入密钥', 'warn');
    State.key = v;
    localStorage.setItem(KEY_STORE, v);
    State.authOK = null;
    gate.remove();
    boot();
  };
  $('gateBtn').onclick = submit;
  $('gateKey').onkeydown = (e) => { if (e.key === 'Enter') submit(); };
  setTimeout(() => $('gateKey')?.focus(), 100);
}
