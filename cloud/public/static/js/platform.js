/* ============================================
   Muse Hub · 多终端形态感知与自适应引擎 (platform.js)
   自动识别 macOS / Windows / iPad (11" 横竖屏) / Android 平板 / 手机
   处理：
   1. 屏幕方向与分辨率感知（实时同步 data-platform / data-device / data-orientation / data-touch）
   2. iPad / 安卓平板虚拟软键盘 visualViewport 实时避让（写入 --kb-inset 与 html.kb-open）
   3. Windows / Android 快捷键文案自动从 ⌘ 适配为 Ctrl+
   4. 注册 PWA Service Worker，支持 iPad Safari / Android Chrome / Edge 一键安装独立桌面 App
   5. 渲染设置页「多端软件形态」实时状态卡片
   ============================================ */

const Platform = {
  info: {
    platform: 'macos',
    device: 'desktop',
    orientation: 'landscape',
    isTouch: false,
    isStandalone: false,
    shell: 'browser',
    width: 0,
    height: 0,
  },

  detect() {
    const ua = navigator.userAgent || '';
    const plat = (navigator.platform || '').toLowerCase();
    const maxTouch = Number(navigator.maxTouchPoints || 0);
    const w = window.innerWidth || document.documentElement.clientWidth || 1200;
    const h = window.innerHeight || document.documentElement.clientHeight || 800;
    const shortEdge = Math.min(window.screen?.width || w, window.screen?.height || h);

    // 1. 识别宿主原生壳形态
    let shell = 'browser';
    if (window.webkit?.messageHandlers?.museDesktop) shell = 'macos-native';
    else if (window.webkit?.messageHandlers?.museIPad) shell = 'ipad-native';
    else if (window.MuseAndroid) shell = 'android-native';
    else if (window.pywebview || window.MuseWindows) shell = 'windows-native';

    // 2. 识别系统平台与终端形态（精准区分 iPadOS 13+ 伪装 MacIntel）
    const isIpad = /iPad/i.test(ua) || (plat === 'macintel' && maxTouch > 1) || shell === 'ipad-native';
    const isIphone = /iPhone|iPod/i.test(ua);
    const isAndroid = /Android/i.test(ua) || shell === 'android-native';
    const isWin = /Windows|Win32|Win64/i.test(ua) || plat.includes('win') || shell === 'windows-native';
    const isMac = !isIpad && (/Macintosh|Mac OS X/i.test(ua) || plat.includes('mac'));

    let platform = 'linux';
    if (isIpad) platform = 'ipados';
    else if (isIphone) platform = 'ios';
    else if (isAndroid) platform = 'android';
    else if (isWin) platform = 'windows';
    else if (isMac) platform = 'macos';

    let device = 'desktop';
    if (isIpad) {
      device = 'ipad';
    } else if (isAndroid) {
      device = (!/Mobile/i.test(ua) || shortEdge >= 600) ? 'android-tablet' : 'mobile';
    } else if (isIphone || (maxTouch > 0 && shortEdge < 600)) {
      device = 'mobile';
    }

    const isTouch = maxTouch > 0 || ('ontouchstart' in window) || isIpad || isAndroid || isIphone;
    const orientation = w >= h ? 'landscape' : 'portrait';
    const isStandalone = shell !== 'browser'
      || Boolean(window.navigator.standalone)
      || Boolean(window.matchMedia && window.matchMedia('(display-mode: standalone)').matches);

    this.info = { platform, device, orientation, isTouch, isStandalone, shell, width: Math.round(w), height: Math.round(h) };

    const root = document.documentElement;
    root.dataset.platform = platform;
    root.dataset.device = device;
    root.dataset.orientation = orientation;
    root.dataset.touch = isTouch ? '1' : '0';
    root.dataset.standalone = isStandalone ? '1' : '0';
    root.dataset.shell = shell;

    // 原生平板壳或非桌面壳在顶栏隐藏“macOS 专属工作台切换”仅在确实不支持时调整提示
    this._syncPlatformLabels();
    this.renderSettingsCard();
    return this.info;
  },

  _syncPlatformLabels() {
    const isNonApple = this.info.platform === 'windows' || this.info.platform === 'android' || this.info.platform === 'linux';
    if (!isNonApple) return;
    // Windows / Android 上把 ⌘ 替换为 Ctrl+
    const cmdBtn = document.querySelector('#cvZoomDock button[onclick*="CommandPalette"]');
    if (cmdBtn && cmdBtn.textContent.trim() === '⌘K') {
      cmdBtn.textContent = 'Ctrl+K';
      cmdBtn.style.fontSize = '9.5px';
      cmdBtn.title = '打开全局快捷命令面板 (Ctrl+K)';
    }
    document.querySelectorAll('[title*="⌘"], [placeholder*="⌘"]').forEach(el => {
      if (el.title && el.title.includes('⌘')) {
        el.title = el.title.replace(/⌘⇧/g, 'Ctrl+Shift+').replace(/⌘/g, 'Ctrl+');
      }
      if (el.placeholder && el.placeholder.includes('⌘')) {
        el.placeholder = el.placeholder.replace(/⌘/g, 'Ctrl+');
      }
    });
  },

  _bindViewportAndOrientation() {
    let rotTimer = null;
    const onResize = () => {
      const prevOri = this.info.orientation;
      this.detect();
      // iPad / 安卓平板横竖屏旋转后，延迟刷新一次画布 SVG 矢量连线与节点投影
      if (prevOri !== this.info.orientation && typeof Canvas !== 'undefined' && State?.page === 'canvas') {
        clearTimeout(rotTimer);
        rotTimer = setTimeout(() => {
          try {
            Canvas.renderAll();
            Canvas.renderMiniMap();
          } catch (_) {}
        }, 160);
      }
    };
    window.addEventListener('resize', onResize);
    window.addEventListener('orientationchange', () => setTimeout(onResize, 120));

    // iPad / 安卓平板虚拟软键盘弹起避让（仅在触控设备生效）
    if (window.visualViewport) {
      const syncKb = () => {
        if (!this.info.isTouch) return;
        const vv = window.visualViewport;
        const inset = Math.max(0, Math.round(window.innerHeight - vv.height - vv.offsetTop));
        const isKb = inset > 120;
        document.documentElement.style.setProperty('--kb-inset', isKb ? `${inset}px` : '0px');
        document.documentElement.classList.toggle('kb-open', isKb);
      };
      window.visualViewport.addEventListener('resize', syncKb);
      window.visualViewport.addEventListener('scroll', syncKb);
    }
  },

  _registerServiceWorker() {
    if (!('serviceWorker' in navigator)) return;
    const proto = window.location.protocol;
    if (proto !== 'https:' && window.location.hostname !== 'localhost' && window.location.hostname !== '127.0.0.1') {
      return;
    }
    navigator.serviceWorker.register('/sw.js').catch(() => {});
  },

  renderSettingsCard() {
    const box = document.getElementById('multiDevicePanel');
    if (!box) return;
    const d = this.info;
    const oriTxt = d.orientation === 'landscape' ? '横屏' : '竖屏';
    const curLabel = {
      ipad: `iPad 平板 (${oriTxt} · ${d.width}×${d.height})`,
      'android-tablet': `Android 平板 (${oriTxt} · ${d.width}×${d.height})`,
      mobile: `手机端 (${oriTxt} · ${d.width}×${d.height})`,
      desktop: d.platform === 'windows'
        ? `Windows 桌面 (${d.width}×${d.height})`
        : (d.platform === 'macos' ? `macOS 桌面 (${d.width}×${d.height})` : `桌面端 (${d.width}×${d.height})`),
    }[d.device] || `${d.platform} (${d.width}×${d.height})`;

    const cards = [
      {
        id: 'macos',
        cur: d.platform === 'macos' && d.device === 'desktop',
        title: '🍎 macOS 原生桌面版',
        badge: '已内置',
        desc: '原生 WKWebView 桌面壳 + 多账号独立隔离工作台，一键打包 .app。',
        meta: 'desktop/MuseHubApp.swift · bash desktop/build_app.sh',
      },
      {
        id: 'windows',
        cur: d.platform === 'windows',
        title: '🪟 Windows 原生桌面版',
        badge: 'Edge WebView2',
        desc: '原生 Edge WebView2 窗口 + 系统托盘守护本地后端 + Ctrl 快捷键自动适配，支持打包单文件 MuseHub.exe。',
        meta: 'clients/windows/start_windows.bat · build_windows_exe.ps1',
      },
      {
        id: 'ipad',
        cur: d.device === 'ipad',
        title: '📱 iPad 版（11 英寸横竖屏专配）',
        badge: '11" 横/竖全适配',
        desc: '专配 11 寸横屏 (1194×834) 与竖屏 (834×1194)：双指捏合缩放、长按右键菜单、软键盘防遮挡；支持 SwiftUI 原生 App 或 Safari「添加到主屏幕」全屏 PWA。',
        meta: 'clients/ipad/MuseHubIPadApp.swift · Safari 添加到主屏幕',
      },
      {
        id: 'android-tablet',
        cur: d.device === 'android-tablet',
        title: '🤖 Android 平板版',
        badge: 'Kotlin + PWA',
        desc: '适配 10"–13" 安卓平板横竖屏与分屏，支持相册视频直传、成片下载到相册、返回键防误退与 Edge-to-Edge 手势条避让。',
        meta: 'clients/android-tablet/ · Chrome 安装应用',
      },
    ];

    box.innerHTML = `
      <div class="hint" style="margin-bottom:8px">
        当前运行终端：<b>${esc(curLabel)}</b> · 模式：<b>${d.isStandalone ? '独立应用窗口' : '浏览器模式'}</b> · 触控增强：<b>${d.isTouch ? '已开启' : '键鼠模式'}</b>
      </div>
      <div class="mt-grid">
        ${cards.map(c => `
          <div class="mt-card${c.cur ? ' is-current' : ''}">
            <div class="mt-card-head">
              <span>${c.title}</span>
              <span class="mt-badge">${c.cur ? '当前终端' : c.badge}</span>
            </div>
            <div class="mt-desc">${c.desc}</div>
            <div class="mt-meta">${esc(c.meta)}</div>
          </div>
        `).join('')}
      </div>`;
  },

  init() {
    this.detect();
    this._bindViewportAndOrientation();
    this._registerServiceWorker();
  },
};

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', () => Platform.init());
} else {
  Platform.init();
}
