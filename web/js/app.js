/* app.js - 启动 */

function boot() {
  const hash = (location.hash || '').replace('#', '').trim();
  const valid = ['accounts', 'import', 'dashboard', 'tasks', 'media', 'settings'];
  goPage(valid.includes(hash) ? hash : 'accounts');
  setInterval(() => {
    if (document.hidden) return;
    if (State.page === 'dashboard' && State.authOK !== false) Dashboard.load(true);
  }, 60000);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && State.authOK !== false) {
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
