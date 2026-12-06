/* app.js - 启动与全局快捷命令面板 (Cmd/Ctrl + K) */

const CommandPalette = {
  _open: false,

  open() {
    if (this._open || State.authOK === false) return;
    this._open = true;
    let activeIdx = 0;

    const buildCommands = (query) => {
      const q = (query || '').trim().toLowerCase();
      const base = [
        { label: '⚡ 打开最佳可用账号', sub: '自动挑选余量最高且不冲突的号', run: () => Accounts.openBestBrowser() },
        { label: '🤖 立即扫描临期自动续登', sub: '对临期/失效可自动登录号无头重登', run: () => Accounts.triggerAutoReloginSweep() },
        { label: '🩺 全账号轻量测活保活', sub: '执行一次轻量 HTTP 会话检测', run: () => Dashboard.keepaliveAll() },
        { label: '👁 切换隐私遮罩 (L)', sub: '模糊邮箱与备注防窥屏', run: () => Accounts.togglePrivacyMask() },
        { label: '+ 粘贴登记卡密', sub: '智能识别多格式账号入库', run: () => Import.openCardImport() },
        { label: '切换到：账号库', sub: '#accounts', run: () => goPage('accounts') },
        { label: '切换到：API 网关与总览看板', sub: '#dashboard', run: () => goPage('dashboard') },
        { label: '切换到：无限创意画布（生图/视频节点）', sub: '#canvas', run: () => goPage('canvas') },
        { label: '切换到：快速登录与导入', sub: '#import', run: () => goPage('import') },
        { label: '切换到：生成任务', sub: '#tasks', run: () => goPage('tasks') },
        { label: '切换到：媒体资产库', sub: '#media', run: () => goPage('media') },
        { label: '切换到：系统设置', sub: '#settings', run: () => goPage('settings') },
      ];
      const accs = (State.accounts || []).slice(0, 200).map(a => ({
        label: `账号：${a.email || a.label || a.id}`,
        sub: [a.remark, a.region_hint, a.pending ? '待登录' : (a.ok === false ? '异常' : '可用')].filter(Boolean).join(' · '),
        searchKey: [a.email, a.label, a.remark, a.region_hint, a.id, ...(a.tags || [])].join(' ').toLowerCase(),
        run: () => {
          goPage('accounts');
          Accounts.searchQuery = a.email || a.label || a.id;
          if ($('accSearch')) $('accSearch').value = Accounts.searchQuery;
          if ($('accSearchClear')) $('accSearchClear').hidden = false;
          Accounts.render();
        },
      }));
      const all = [...base, ...accs];
      if (!q) return base.concat(accs.slice(0, 6));
      return all.filter(it => (it.searchKey || (it.label + ' ' + it.sub).toLowerCase()).includes(q)).slice(0, 14);
    };

    openModal({
      title: '⌘K 快捷命令与账号跳转',
      body: `
        <input type="text" id="cmdPaletteInput" placeholder="输入命令、页面或账号邮箱/备注/标签…（↑↓选择，Enter执行，Esc关闭）" autocomplete="off">
        <div id="cmdPaletteList" class="cmd-palette-list"></div>`,
      footer: '<span class="text-muted" style="font-size:11.5px">提示：随时按 ⌘K / Ctrl+K 打开</span>',
      onMount(ov, closeFn) {
        const inp = ov.querySelector('#cmdPaletteInput');
        const listEl = ov.querySelector('#cmdPaletteList');
        let items = [];

        const finishClose = () => {
          CommandPalette._open = false;
          closeFn();
        };
        ov.querySelector('[data-close]').onclick = finishClose;
        ov.onclick = (e) => { if (e.target === ov) finishClose(); };

        const renderList = () => {
          items = buildCommands(inp.value);
          if (activeIdx >= items.length) activeIdx = Math.max(0, items.length - 1);
          if (!items.length) {
            listEl.innerHTML = '<div class="text-muted" style="padding:14px;text-align:center;font-size:12.5px">无匹配命令或账号</div>';
            return;
          }
          listEl.innerHTML = items.map((it, i) => `
            <button type="button" class="cmd-palette-item ${i === activeIdx ? 'is-active' : ''}" data-cmd-idx="${i}">
              <span>${esc(it.label)}</span>
              <span class="cmd-sub">${esc(it.sub || '')}</span>
            </button>`).join('');
          listEl.querySelectorAll('[data-cmd-idx]').forEach(btn => {
            btn.onclick = () => {
              const target = items[Number(btn.dataset.cmdIdx)];
              finishClose();
              if (target && target.run) target.run();
            };
          });
        };

        inp.oninput = () => { activeIdx = 0; renderList(); };
        inp.onkeydown = (e) => {
          if (e.key === 'ArrowDown') {
            e.preventDefault();
            if (items.length) { activeIdx = (activeIdx + 1) % items.length; renderList(); }
          } else if (e.key === 'ArrowUp') {
            e.preventDefault();
            if (items.length) { activeIdx = (activeIdx - 1 + items.length) % items.length; renderList(); }
          } else if (e.key === 'Enter') {
            e.preventDefault();
            const target = items[activeIdx];
            finishClose();
            if (target && target.run) target.run();
          } else if (e.key === 'Escape') {
            e.preventDefault();
            finishClose();
          }
        };
        renderList();
        setTimeout(() => inp.focus(), 40);
      },
      onClose() {
        CommandPalette._open = false;
      },
    });
  },
};

let _bootListenersBound = false;

function boot() {
  const hash = (location.hash || '').replace('#', '').trim();
  const valid = ['accounts', 'import', 'dashboard', 'canvas', 'tasks', 'media', 'settings'];
  goPage(valid.includes(hash) ? hash : 'accounts');
  if (_bootListenersBound) return;
  _bootListenersBound = true;
  setInterval(() => {
    if (document.hidden) return;
    if (State.page === 'dashboard' && State.authOK !== false) Dashboard.load(true);
  }, 60000);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && State.authOK !== false) {
      // 15 秒冷却节流，避免频繁切窗口触发无谓全量刷新
      if (Date.now() - (State.lastStatusRefreshAt || 0) < 15000) return;
      if (State.page === 'dashboard' && typeof Dashboard !== 'undefined') Dashboard.load(true);
      else if (State.page === 'accounts' && typeof Accounts !== 'undefined') Accounts.load(true);
    }
  });
}

document.addEventListener('DOMContentLoaded', () => {
  initTheme();

  $$('.side-nav-item[data-page]').forEach(btn => {
    btn.onclick = () => {
      goPage(btn.dataset.page);
      history.replaceState({}, '', '#' + btn.dataset.page);
    };
  });

  window.addEventListener('hashchange', () => {
    const h = (location.hash || '').replace('#', '').trim();
    if (h && h !== State.page) goPage(h);
  });

  document.addEventListener('keydown', (e) => {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
      e.preventDefault();
      CommandPalette.open();
    }
  });

  $('btnTheme').onclick = toggleTheme;

  const urlKey = new URLSearchParams(location.search).get('key');
  if (urlKey) {
    State.key = urlKey;
    localStorage.setItem(KEY_STORE, urlKey);
    history.replaceState({}, '', location.pathname + location.hash);
  }

  if (!State.key) {
    State.authOK = false;
    renderAuthGate();
    return;
  }
  boot();
});
