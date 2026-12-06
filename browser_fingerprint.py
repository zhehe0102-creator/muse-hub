"""每账号独立防关联浏览器指纹引擎（确定性派生 + CDP 原生注入 + 窗口防串号徽章）。"""
from __future__ import annotations

import hashlib
import json
import time
from typing import Any

# 按账号地区节点映射匹配的时区与语言，避免 IP 地区与浏览器时区/语言矛盾触发风控
REGION_PROFILES: dict[str, tuple[str, str, str]] = {
    "JP": ("Asia/Tokyo", "ja-JP", "ja-JP,ja;q=0.9,en-US;q=0.8,en;q=0.7"),
    "US": ("America/Los_Angeles", "en-US", "en-US,en;q=0.9"),
    "SG": ("Asia/Singapore", "en-SG", "en-SG,en-US;q=0.9,en;q=0.8"),
    "HK": ("Asia/Hong_Kong", "zh-HK", "zh-HK,zh-TW;q=0.9,en-US;q=0.8,en;q=0.7"),
    "TW": ("Asia/Taipei", "zh-TW", "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7"),
    "KR": ("Asia/Seoul", "ko-KR", "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7"),
    "GB": ("Europe/London", "en-GB", "en-GB,en;q=0.9"),
    "UK": ("Europe/London", "en-GB", "en-GB,en;q=0.9"),
    "DE": ("Europe/Berlin", "de-DE", "de-DE,de;q=0.9,en-US;q=0.8,en;q=0.7"),
    "FR": ("Europe/Paris", "fr-FR", "fr-FR,fr;q=0.9,en-US;q=0.8,en;q=0.7"),
    "CA": ("America/Toronto", "en-CA", "en-CA,en-US;q=0.9,en;q=0.8"),
    "AU": ("Australia/Sydney", "en-AU", "en-AU,en;q=0.9"),
    "NL": ("Europe/Amsterdam", "nl-NL", "nl-NL,nl;q=0.9,en-US;q=0.8,en;q=0.7"),
}

_DEFAULT_REGION = ("America/Los_Angeles", "en-US", "en-US,en;q=0.9")

_SCREEN_PRESETS = [
    (1440, 900, 1340, 840, 2),
    (1512, 982, 1380, 880, 2),
    (1680, 1050, 1420, 900, 2),
    (1728, 1117, 1440, 910, 2),
    (1920, 1080, 1360, 860, 1),
    (1366, 768, 1280, 740, 1),
    (1600, 900, 1360, 840, 1),
    (2560, 1440, 1460, 920, 2),
]

_MAC_OS_VERSIONS = [
    "10_15_7",
    "10_15_7",
    "10_15_7",
]

_CHROME_VERSIONS = [
    "134.0.0.0",
    "135.0.0.0",
    "136.0.0.0",
    "137.0.0.0",
    "138.0.0.0",
]

_HARDWARE_CORES = [4, 8, 10, 12, 16]
_DEVICE_MEMORIES = [8, 16]

_WEBGL_RENDERERS = [
    "ANGLE (Apple, ANGLE Metal Renderer: Apple M1, Unspecified Version)",
    "ANGLE (Apple, ANGLE Metal Renderer: Apple M1 Pro, Unspecified Version)",
    "ANGLE (Apple, ANGLE Metal Renderer: Apple M2, Unspecified Version)",
    "ANGLE (Apple, ANGLE Metal Renderer: Apple M2 Pro, Unspecified Version)",
    "ANGLE (Apple, ANGLE Metal Renderer: Apple M3, Unspecified Version)",
    "ANGLE (Apple, ANGLE Metal Renderer: Apple M3 Pro, Unspecified Version)",
    "ANGLE (Apple, ANGLE Metal Renderer: Apple M4, Unspecified Version)",
]


def _pick(digest: bytes, offset: int, seq: list[Any]):
    val = int.from_bytes(digest[offset:offset + 4], "big")
    return seq[val % len(seq)]


def normalize_region(region_hint: str | None) -> str:
    code = (region_hint or "").strip().upper()
    if not code:
        return ""
    aliases = {
        "JAPAN": "JP", "日本": "JP",
        "USA": "US", "美国": "US", "美区": "US",
        "SINGAPORE": "SG", "新加坡": "SG",
        "HONGKONG": "HK", "香港": "HK",
        "TAIWAN": "TW", "台湾": "TW",
        "KOREA": "KR", "韩国": "KR",
        "UK": "GB", "英国": "GB",
        "GERMANY": "DE", "德国": "DE",
    }
    return aliases.get(code, code[:2] if code[:2] in REGION_PROFILES else code)


def generate_fingerprint(
    account_id: str,
    region_hint: str = "",
    seed_salt: str = "",
    overrides: dict | None = None,
) -> dict[str, Any]:
    """按账号 ID 确定性生成独立且稳定的浏览器指纹配置。"""
    raw_key = f"muse-hub-fp-v1:{account_id}:{seed_salt}".encode("utf-8")
    digest = hashlib.sha256(raw_key).digest()
    seed = (int.from_bytes(digest[0:4], "big") % 2147483640) + 1
    fp_id = "FP-" + digest[:3].hex().upper()

    sw, sh, ww, wh, dpr = _pick(digest, 4, _SCREEN_PRESETS)
    cores = _pick(digest, 8, _HARDWARE_CORES)
    mem = _pick(digest, 12, _DEVICE_MEMORIES)
    chrome_ver = _pick(digest, 16, _CHROME_VERSIONS)
    macos_ver = _pick(digest, 20, _MAC_OS_VERSIONS)
    webgl_renderer = _pick(digest, 24, _WEBGL_RENDERERS)

    reg = normalize_region(region_hint)
    tz, locale, accept_lang = REGION_PROFILES.get(reg, _DEFAULT_REGION)

    ua = (
        f"Mozilla/5.0 (Macintosh; Intel Mac OS X {macos_ver}) "
        f"AppleWebKit/537.36 (KHTML, like Gecko) "
        f"Chrome/{chrome_ver} Safari/537.36"
    )

    fp: dict[str, Any] = {
        "fp_id": fp_id,
        "seed": seed,
        "salt": seed_salt,
        "platform": "MacIntel",
        "ua_platform": "macOS",
        "chrome_version": chrome_ver,
        "user_agent": ua,
        "screen_width": sw,
        "screen_height": sh,
        "window_width": ww,
        "window_height": wh,
        "device_scale_factor": dpr,
        "hardware_concurrency": cores,
        "device_memory": mem,
        "webgl_vendor": "Google Inc. (Apple)",
        "webgl_renderer": webgl_renderer,
        "region": reg or "US",
        "timezone": tz,
        "locale": locale,
        "accept_language": accept_lang,
        "webrtc_policy": "disable_non_proxied_udp",
        "created_at": int(time.time()),
    }
    if overrides and isinstance(overrides, dict):
        for k in ("timezone", "locale", "accept_language", "window_width",
                  "window_height", "hardware_concurrency", "device_memory", "region"):
            if overrides.get(k):
                fp[k] = overrides[k]
    return fp


def ensure_fingerprint(account: dict | None) -> dict[str, Any]:
    """读取账号已持久化指纹；若无则自动生成一份确定性指纹。"""
    acc = account or {}
    existing = acc.get("fingerprint")
    if isinstance(existing, dict) and existing.get("fp_id") and existing.get("user_agent"):
        return existing
    return generate_fingerprint(
        str(acc.get("id") or "default"),
        region_hint=str(acc.get("region_hint") or ""),
    )


def chrome_isolation_flags(fp: dict[str, Any], headless: bool = False) -> list[str]:
    """返回 Chrome 原生防关联、防 WebRTC 泄露与禁系统串号启动参数。
    可见桌面窗口省略 --disable-blink-features=AutomationControlled，避免 Chrome 顶部弹出
    「不受支持的命令行标记」黄条警告（webdriver 隐藏仍由 CDP 脚本在页面层完整生效）。"""
    ww = int(fp.get("window_width") or 1360)
    wh = int(fp.get("window_height") or 880)
    locale = str(fp.get("locale") or "en-US")
    flags = [
        f"--window-size={ww},{wh}",
        f"--lang={locale}",
        "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
        "--disable-sync",
        "--use-mock-keychain",
        "--password-store=basic",
        "--disable-background-networking",
        "--disable-component-update",
        "--no-pings",
        "--disable-features=MediaRouter,Translate",
    ]
    if headless:
        flags.append("--disable-blink-features=AutomationControlled")
    return flags


def build_stealth_script(fp: dict[str, Any], badge_info: dict[str, Any] | None = None) -> str:
    """生成通过 CDP Page.addScriptToEvaluateOnNewDocument 注入的独立指纹与防串号脚本。"""
    cfg = {
        "seed": int(fp.get("seed") or 1337),
        "fpId": str(fp.get("fp_id") or ""),
        "platform": str(fp.get("platform") or "MacIntel"),
        "cores": int(fp.get("hardware_concurrency") or 8),
        "memory": int(fp.get("device_memory") or 8),
        "screenW": int(fp.get("screen_width") or 1440),
        "screenH": int(fp.get("screen_height") or 900),
        "timezone": str(fp.get("timezone") or "America/Los_Angeles"),
        "locale": str(fp.get("locale") or "en-US"),
        "languages": [p.split(";")[0].strip() for p in str(fp.get("accept_language") or "en-US,en").split(",") if p.strip()],
        "webglVendor": str(fp.get("webgl_vendor") or "Google Inc. (Apple)"),
        "webglRenderer": str(fp.get("webgl_renderer") or "ANGLE (Apple, ANGLE Metal Renderer: Apple M2, Unspecified Version)"),
        "badge": badge_info or None,
    }
    cfg_json = json.dumps(cfg, ensure_ascii=False)
    return f"""(() => {{
  if (window.__MUSE_HUB_SHIELD_ACTIVE__) return;
  Object.defineProperty(window, '__MUSE_HUB_SHIELD_ACTIVE__', {{ value: true, enumerable: false }});
  const CFG = {cfg_json};

  const defineProp = (obj, prop, getter) => {{
    try {{
      Object.defineProperty(obj, prop, {{ get: getter, configurable: true }});
    }} catch (e) {{}}
  }};

  // 1. 清除自动化标记并统一每账号固定硬件/语言指纹
  defineProp(Navigator.prototype, 'webdriver', () => undefined);
  defineProp(Navigator.prototype, 'hardwareConcurrency', () => CFG.cores);
  defineProp(Navigator.prototype, 'deviceMemory', () => CFG.memory);
  defineProp(Navigator.prototype, 'platform', () => CFG.platform);
  if (CFG.locale) defineProp(Navigator.prototype, 'language', () => CFG.locale);
  if (CFG.languages && CFG.languages.length) {{
    const langs = Object.freeze(CFG.languages.slice());
    defineProp(Navigator.prototype, 'languages', () => langs);
  }}

  // 2. 屏幕尺寸隔离
  if (CFG.screenW && CFG.screenH) {{
    defineProp(Screen.prototype, 'width', () => CFG.screenW);
    defineProp(Screen.prototype, 'height', () => CFG.screenH);
    defineProp(Screen.prototype, 'availWidth', () => CFG.screenW);
    defineProp(Screen.prototype, 'availHeight', () => Math.max(600, CFG.screenH - 36));
  }}

  // 2b. 时区隔离（保证独立 Chrome 与桌面 WKWebView 返回完全一致的 IANA 时区与 UTC 偏移）
  if (CFG.timezone) {{
    try {{
      const origDTF = Intl.DateTimeFormat;
      const origResolved = origDTF.prototype.resolvedOptions;
      const calcOffsetMin = (dateObj) => {{
        try {{
          const parts = new origDTF('en-US', {{ timeZone: CFG.timezone, timeZoneName: 'shortOffset' }}).formatToParts(dateObj);
          const tzPart = parts.find(p => p.type === 'timeZoneName');
          const txt = tzPart ? tzPart.value : '';
          if (txt === 'GMT' || txt === 'UTC') return 0;
          const m = txt.match(/GMT([+-])(\\d{{1,2}})(?::?(\\d{{2}}))?/);
          if (m) {{
            const sign = m[1] === '+' ? -1 : 1;
            return sign * (parseInt(m[2], 10) * 60 + parseInt(m[3] || '0', 10));
          }}
        }} catch (e) {{}}
        return null;
      }};
      origDTF.prototype.resolvedOptions = function() {{
        const opts = origResolved.apply(this, arguments);
        if (opts && !this.__explicitTZ) {{
          try {{ opts.timeZone = CFG.timezone; }} catch (e) {{}}
        }}
        return opts;
      }};
      const WrappedDTF = function(locales, options) {{
        const explicit = Boolean(options && options.timeZone);
        const merged = explicit ? options : Object.assign({{}}, options || {{}}, {{ timeZone: CFG.timezone }});
        const inst = new origDTF(locales || CFG.locale, merged);
        if (explicit) {{
          try {{ Object.defineProperty(inst, '__explicitTZ', {{ value: true }}); }} catch (e) {{}}
        }}
        return inst;
      }};
      WrappedDTF.prototype = origDTF.prototype;
      WrappedDTF.supportedLocalesOf = origDTF.supportedLocalesOf;
      Intl.DateTimeFormat = WrappedDTF;
      const origGetTzOffset = Date.prototype.getTimezoneOffset;
      Date.prototype.getTimezoneOffset = function() {{
        const v = calcOffsetMin(this);
        return v !== null ? v : origGetTzOffset.apply(this, arguments);
      }};
    }} catch (e) {{}}
  }}

  // 3. WebGL 渲染器/厂商确定性伪装
  const patchWebGL = (proto) => {{
    if (!proto || !proto.getParameter) return;
    const orig = proto.getParameter;
    proto.getParameter = function(param) {{
      if (param === 37445) return CFG.webglVendor;
      if (param === 37446) return CFG.webglRenderer;
      return orig.apply(this, arguments);
    }};
  }};
  try {{ patchWebGL(window.WebGLRenderingContext && WebGLRenderingContext.prototype); }} catch (e) {{}}
  try {{ patchWebGL(window.WebGL2RenderingContext && WebGL2RenderingContext.prototype); }} catch (e) {{}}

  // 4. Canvas 2D 确定性微量扰动（同账号恒定、跨账号唯一，视觉完全无感）
  const noiseDelta = ((CFG.seed % 3) - 1) || 1;
  const noiseOffset = (CFG.seed % 17) + 3;
  try {{
    const origGetImageData = CanvasRenderingContext2D.prototype.getImageData;
    CanvasRenderingContext2D.prototype.getImageData = function(x, y, w, h) {{
      const img = origGetImageData.apply(this, arguments);
      if (img && img.data && img.data.length > 16) {{
        const idx = (noiseOffset * 4) % (img.data.length - 4);
        img.data[idx] = Math.max(0, Math.min(255, img.data[idx] + noiseDelta));
      }}
      return img;
    }};
    const origToDataURL = HTMLCanvasElement.prototype.toDataURL;
    HTMLCanvasElement.prototype.toDataURL = function() {{
      try {{
        if (this.width > 8 && this.height > 8 && this.width <= 1024 && this.height <= 1024) {{
          const ctx = this.getContext('2d');
          if (ctx) {{
            const px = origGetImageData.call(ctx, 1, 1, 1, 1);
            px.data[0] = Math.max(0, Math.min(255, px.data[0] + noiseDelta));
            ctx.putImageData(px, 1, 1);
          }}
        }}
      }} catch (e) {{}}
      return origToDataURL.apply(this, arguments);
    }};
  }} catch (e) {{}}

  // 5. AudioContext 确定性微量扰动
  try {{
    const audioEps = ((CFG.seed % 97) + 1) * 1e-7;
    const origGetChannel = AudioBuffer.prototype.getChannelData;
    AudioBuffer.prototype.getChannelData = function() {{
      const arr = origGetChannel.apply(this, arguments);
      if (arr && arr.length > 32 && !arr.__museNoised) {{
        arr[noiseOffset % arr.length] += audioEps;
        try {{ Object.defineProperty(arr, '__museNoised', {{ value: true }}); }} catch (e) {{}}
      }}
      return arr;
    }};
  }} catch (e) {{}}

  // 5b. MediaDevices 硬件枚举隔离（按账号 seed 派生唯一稳定的设备哈希，防同机硬件关联）
  try {{
    if (navigator.mediaDevices && navigator.mediaDevices.enumerateDevices) {{
      const mkHex = (n) => {{
        let h = ((CFG.seed * 2654435761) ^ (n * 2246822519)) >>> 0;
        let out = '';
        for (let i = 0; i < 8; i++) {{
          h = (Math.imul(h ^ (h >>> 15), 2246822507) + i * 1013904223) >>> 0;
          out += h.toString(16).padStart(8, '0');
        }}
        return out;
      }};
      const grp = mkHex(99);
      const fakeList = [
        {{ deviceId: 'default', kind: 'audioinput', label: '', groupId: grp }},
        {{ deviceId: mkHex(1), kind: 'audioinput', label: '', groupId: grp }},
        {{ deviceId: 'default', kind: 'audiooutput', label: '', groupId: grp }},
        {{ deviceId: mkHex(2), kind: 'audiooutput', label: '', groupId: grp }},
        {{ deviceId: mkHex(3), kind: 'videoinput', label: '', groupId: mkHex(77) }},
      ];
      navigator.mediaDevices.enumerateDevices = () => Promise.resolve(
        fakeList.map(d => Object.assign({{ toJSON: () => ({{ ...d }}) }}, d))
      );
    }}
  }} catch (e) {{}}

  // 5c. WebRTC JS 层二次防泄露（屏蔽内网/宿主机 host candidate，配合 Chrome 启动参数双重防护）
  try {{
    const OrigPC = window.RTCPeerConnection || window.webkitRTCPeerConnection;
    if (OrigPC) {{
      const isPrivateIce = (candStr) => {{
        if (!candStr || typeof candStr !== 'string') return false;
        return /\\b(?:10\\.\\d+\\.\\d+\\.\\d+|192\\.168\\.\\d+\\.\\d+|172\\.(?:1[6-9]|2\\d|3[01])\\.\\d+\\.\\d+|fe80:[0-9a-f:]+)\\b/i.test(candStr)
          || /\\btyp\\s+host\\b/i.test(candStr);
      }};
      const WrappedPC = function(config, constraints) {{
        const safeCfg = config && typeof config === 'object'
          ? Object.assign({{}}, config, {{ iceTransportPolicy: 'relay' }})
          : {{ iceTransportPolicy: 'relay' }};
        const pc = new OrigPC(safeCfg, constraints);
        const origAddListener = pc.addEventListener.bind(pc);
        pc.addEventListener = function(type, listener, opts) {{
          if (type === 'icecandidate' && typeof listener === 'function') {{
            return origAddListener(type, function(ev) {{
              if (ev && ev.candidate && isPrivateIce(ev.candidate.candidate)) return;
              return listener.call(this, ev);
            }}, opts);
          }}
          return origAddListener(type, listener, opts);
        }};
        try {{
          const desc = Object.getOwnPropertyDescriptor(OrigPC.prototype, 'onicecandidate');
          if (desc && desc.set) {{
            Object.defineProperty(pc, 'onicecandidate', {{
              configurable: true,
              get: () => desc.get ? desc.get.call(pc) : null,
              set: (fn) => {{
                if (typeof fn !== 'function') return desc.set.call(pc, fn);
                return desc.set.call(pc, function(ev) {{
                  if (ev && ev.candidate && isPrivateIce(ev.candidate.candidate)) return;
                  return fn.call(this, ev);
                }});
              }},
            }});
          }}
        }} catch (e) {{}}
        return pc;
      }};
      WrappedPC.prototype = OrigPC.prototype;
      window.RTCPeerConnection = WrappedPC;
      if (window.webkitRTCPeerConnection) window.webkitRTCPeerConnection = WrappedPC;
    }}
  }} catch (e) {{}}

  // 5d. ClientRects 亚像素确定性微扰（视觉无感，避免跨号字体/布局指纹碰撞）
  try {{
    const rectEps = (((CFG.seed % 19) - 9) || 1) * 1e-5;
    const origRect = Element.prototype.getBoundingClientRect;
    Element.prototype.getBoundingClientRect = function() {{
      const r = origRect.apply(this, arguments);
      if (!r || !r.width || !r.height) return r;
      try {{
        return new DOMRect(r.x + rectEps, r.y + rectEps, r.width + rectEps, r.height + rectEps);
      }} catch (e) {{
        return r;
      }}
    }};
  }} catch (e) {{}}

  // 6. 可见独立窗口防误登身份徽章（仅主文档注入，可点击折叠，绝不遮挡操作）
  if (CFG.badge && window === window.top) {{
    const B = CFG.badge;
    const tagPrefix = '[' + (B.shortName || B.fpId || 'Muse') + (B.region ? '·' + B.region : '') + '] ';
    const syncTitle = () => {{
      try {{
        if (document.title && !document.title.startsWith(tagPrefix)) {{
          document.title = tagPrefix + document.title;
        }}
      }} catch (e) {{}}
    }};
    const mountBadge = () => {{
      try {{
        if (!document.body || document.getElementById('__muse_hub_iso_badge')) return;
        const wrap = document.createElement('div');
        wrap.id = '__muse_hub_iso_badge';
        const dotColor = B.color || '#10b981';
        wrap.setAttribute('title', 'Muse Hub 独立隔离浏览器 · 点击可折叠/展开');
        wrap.style.cssText = [
          'position:fixed', 'right:12px', 'bottom:12px', 'z-index:2147483647',
          'display:flex', 'align-items:center', 'gap:7px', 'padding:5px 10px',
          'border-radius:999px', 'background:rgba(15,23,42,0.84)', 'color:#f8fafc',
          'font:600 11px/1.2 -apple-system,BlinkMacSystemFont,sans-serif',
          'backdrop-filter:blur(8px)', 'box-shadow:0 6px 18px rgba(0,0,0,0.28)',
          'border:1px solid rgba(255,255,255,0.16)', 'cursor:pointer', 'user-select:none',
          'transition:opacity .2s ease'
        ].join(';');
        const dot = document.createElement('span');
        dot.style.cssText = 'width:8px;height:8px;border-radius:50%;flex-shrink:0;background:' + dotColor + ';box-shadow:0 0 8px ' + dotColor;
        const txt = document.createElement('span');
        txt.textContent = (B.shortName || '独立分身') + ' · ' + (B.fpId || '') + (B.proxy ? ' · 独立代理' : '');
        wrap.appendChild(dot);
        wrap.appendChild(txt);
        let collapsed = false;
        wrap.onclick = () => {{
          collapsed = !collapsed;
          txt.style.display = collapsed ? 'none' : '';
          wrap.style.padding = collapsed ? '6px' : '5px 10px';
          wrap.style.opacity = collapsed ? '0.65' : '1';
        }};
        document.body.appendChild(wrap);
        syncTitle();
      }} catch (e) {{}}
    }};
    if (document.readyState === 'loading') {{
      document.addEventListener('DOMContentLoaded', mountBadge, {{ once: true }});
    }} else {{
      mountBadge();
    }}
    setInterval(syncTitle, 2500);
  }}
}})();"""


def apply_cdp_fingerprint(cdp, fp: dict[str, Any], badge_info: dict[str, Any] | None = None):
    """通过 CDP 向当前页面注入时区、语言、UA、CPU 核心数与防关联脚本。"""
    try:
        cdp.send("Page.enable", timeout=5)
    except Exception:  # noqa: BLE001
        pass

    tz = fp.get("timezone")
    if tz:
        try:
            cdp.send("Emulation.setTimezoneOverride", {"timezoneId": tz}, timeout=5)
        except Exception:  # noqa: BLE001
            pass

    locale = fp.get("locale")
    if locale:
        try:
            cdp.send("Emulation.setLocaleOverride", {"locale": locale}, timeout=5)
        except Exception:  # noqa: BLE001
            pass

    ua = fp.get("user_agent")
    accept_lang = fp.get("accept_language")
    if ua:
        params: dict[str, Any] = {
            "userAgent": ua,
            "platform": fp.get("platform") or "MacIntel",
        }
        if accept_lang:
            params["acceptLanguage"] = accept_lang
        try:
            cdp.send("Emulation.setUserAgentOverride", params, timeout=5)
        except Exception:  # noqa: BLE001
            pass

    cores = fp.get("hardware_concurrency")
    if cores:
        try:
            cdp.send("Emulation.setHardwareConcurrencyOverride", {"hardwareConcurrency": int(cores)}, timeout=5)
        except Exception:  # noqa: BLE001
            pass

    script = build_stealth_script(fp, badge_info=badge_info)
    try:
        cdp.send("Page.addScriptToEvaluateOnNewDocument", {"source": script}, timeout=5)
    except Exception:  # noqa: BLE001
        pass
    try:
        cdp.js(script, timeout=5)
    except Exception:  # noqa: BLE001
        pass
