/* ============================================
   Muse Hub · PWA Service Worker (sw.js)
   用于 iPad Safari「添加到主屏幕」、Android Chrome/Edge「安装应用」与 Windows PWA 离线外壳加速
   仅缓存静态壳资源，绝不缓存 /v1/*、/admin/* 动态 API 与视频流
   ============================================ */

const CACHE_NAME = 'muse-hub-shell-v22';
const SHELL_URLS = [
  '/manifest.json',
  '/static/icon.svg',
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(SHELL_URLS)).catch(() => {})
  );
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k)))
    )
  );
  self.clients.claim();
});

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;

  // API、媒体视频流、同步接口一律直连网络，不做拦截缓存
  if (
    url.pathname.startsWith('/v1/') ||
    url.pathname.startsWith('/admin/') ||
    url.pathname.startsWith('/api/')
  ) {
    return;
  }

  // 静态资源采用 Network-First，断网时回退缓存
  if (url.pathname.startsWith('/static/') || url.pathname === '/manifest.json') {
    event.respondWith(
      fetch(req)
        .then((res) => {
          if (res && res.ok) {
            const copy = res.clone();
            caches.open(CACHE_NAME).then((c) => c.put(req, copy)).catch(() => {});
          }
          return res;
        })
        .catch(() => caches.match(req))
    );
  }
});
