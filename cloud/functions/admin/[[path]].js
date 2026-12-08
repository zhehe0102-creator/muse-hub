import {
  extractOtpCodes,
  generateTotp,
  normalizeTotpSecret,
  parseAccountCards,
} from "../_shared/card_parser.js";
import {
  accountExpiry,
  addAccount,
  computeStats,
  deleteAccount,
  exportSyncSnapshot,
  getAccountByEmail,
  getAccountById,
  getAllAccounts,
  getSetting,
  mergeSyncSnapshot,
  publicAccount,
  saveAccount,
  setSetting,
} from "../_shared/db.js";

function jsonResp(data, status = 200, extraHeaders = {}) {
  return new Response(JSON.stringify(data), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
      ...extraHeaders,
    },
  });
}

function errResp(detail, status = 400) {
  return jsonResp({ detail }, status);
}

function maskSecret(val) {
  if (!val) return "";
  if (val.length <= 4) return "••••";
  return val.slice(0, 2) + "•".repeat(Math.min(8, val.length - 4)) + val.slice(-2);
}

function parseProxyInput(raw) {
  if (!raw) return {};
  if (typeof raw === "string") {
    const s = raw.trim();
    if (!s) return {};
    try {
      const u = new URL(s);
      const user = decodeURIComponent(u.username || "");
      const pass = decodeURIComponent(u.password || "");
      const cleanServer = `${u.protocol}//${u.hostname}${u.port ? ":" + u.port : ""}`;
      return { server: cleanServer, username: user, password: pass };
    } catch {
      return { server: s, username: "", password: "" };
    }
  }
  if (typeof raw === "object") {
    const s = String(raw.server || "").trim();
    if (!s) return {};
    const parsed = parseProxyInput(s);
    return {
      server: parsed.server || s,
      username: raw.username !== undefined ? String(raw.username) : parsed.username,
      password: raw.password !== undefined ? String(raw.password) : parsed.password,
    };
  }
  return {};
}

function parseCookieText(text) {
  const raw = (text || "").trim();
  if (!raw) return {};
  if (raw.startsWith("{")) {
    try {
      const obj = JSON.parse(raw);
      if (obj && typeof obj === "object" && !Array.isArray(obj)) {
        const out = {};
        for (const [k, v] of Object.entries(obj)) {
          if (typeof v !== "object") out[String(k)] = String(v);
        }
        return out;
      }
    } catch { /* ignore */ }
  }
  const out = {};
  for (const part of raw.split(/[;\n]+/)) {
    const p = part.trim().replace(/^set-cookie:\s*/i, "").replace(/^cookie:\s*/i, "");
    const idx = p.indexOf("=");
    if (idx <= 0) continue;
    const k = p.slice(0, idx).trim();
    const v = p.slice(idx + 1).trim();
    if (k) out[k] = v;
  }
  return out;
}

async function timingSafeEqualStr(a, b) {
  const enc = new TextEncoder();
  const [ha, hb] = await Promise.all([
    crypto.subtle.digest("SHA-256", enc.encode(String(a || ""))),
    crypto.subtle.digest("SHA-256", enc.encode(String(b || ""))),
  ]);
  const ua = new Uint8Array(ha);
  const ub = new Uint8Array(hb);
  let diff = 0;
  for (let i = 0; i < ua.length; i++) diff |= ua[i] ^ ub[i];
  return diff === 0;
}

async function checkAuth(request, env) {
  const expected = String(env.MUSE2API_KEY || "").trim();
  // Fail-Closed：云端公网节点未配置 MUSE2API_KEY 时严禁裸奔放行
  if (!expected) return { ok: false, status: 503, message: "云端节点未配置 MUSE2API_KEY，已拒绝访问（Fail-Closed 安全保护）" };
  const auth = request.headers.get("Authorization") || "";
  const token = auth.toLowerCase().startsWith("bearer ") ? auth.slice(7).trim() : "";
  if (!token) return { ok: false, status: 401, message: "缺少 Authorization: Bearer <key>" };
  const matched = await timingSafeEqualStr(token, expected);
  return matched ? { ok: true } : { ok: false, status: 401, message: "API Key 无效或未输入" };
}

async function readJsonBody(request) {
  try {
    const text = await request.text();
    return text ? JSON.parse(text) : {};
  } catch {
    return {};
  }
}

function isPrivateOrLocalHost(rawUrl) {
  try {
    const u = new URL(rawUrl);
    if (u.protocol !== "http:" && u.protocol !== "https:") return true;
    const h = (u.hostname || "").replace(/^\[|\]$/g, "").toLowerCase();
    if (!h || h === "localhost" || h.endsWith(".localhost") || h.endsWith(".local") || h.endsWith(".internal")) return true;
    if (h === "::1" || h.startsWith("fe80:") || h.startsWith("fc") || h.startsWith("fd")) return true;
    const m = h.match(/^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/);
    if (m) {
      const [a, b] = [Number(m[1]), Number(m[2])];
      if (a === 10 || a === 127 || a === 0) return true;
      if (a === 169 && b === 254) return true;
      if (a === 172 && b >= 16 && b <= 31) return true;
      if (a === 192 && b === 168) return true;
      if (a === 100 && b >= 64 && b <= 127) return true;
    }
    return false;
  } catch {
    return true;
  }
}

async function fetchWithTimeout(url, options = {}, timeoutMs = 15000) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    return await fetch(url, { ...options, redirect: "manual", signal: ctrl.signal });
  } finally {
    clearTimeout(timer);
  }
}

export async function onRequest(context) {
  try {
    return await _handleRequest(context);
  } catch (e) {
    return errResp(`云端服务处理异常: ${e && e.message ? e.message : String(e)}`, 500);
  }
}

async function _handleRequest(context) {
  const { request, env, params } = context;
  const method = request.method.toUpperCase();

  if (method === "OPTIONS") {
    return new Response(null, {
      status: 204,
      headers: {
        "Access-Control-Allow-Origin": request.headers.get("Origin") || "*",
        "Access-Control-Allow-Methods": "GET, POST, PUT, PATCH, DELETE, OPTIONS",
        "Access-Control-Allow-Headers": "Authorization, Content-Type",
        "Access-Control-Max-Age": "86400",
      },
    });
  }

  const authRes = await checkAuth(request, env);
  if (!authRes.ok) {
    return errResp(authRes.message, authRes.status);
  }

  const db = env.DB;
  if (!db) {
    return errResp("D1 数据库未绑定（缺少 DB 绑定）", 500);
  }

  const segs = Array.isArray(params.path) ? params.path : params.path ? [params.path] : [];
  const path = "/" + segs.join("/");
  const url = new URL(request.url);
  const origin = url.origin;

  // ---------- 总览与状态 ----------
  if (method === "GET" && path === "/status") {
    const all = await getAllAccounts(db);
    return jsonResp({
      accounts: all.map(publicAccount),
      stats: computeStats(all),
      active_account_id: null,
      open_browsers: {},
      conservative_mode: true,
      legacy_sources: [],
      generation_queue: { queue_timeout: 3600 },
      tasks: [],
      media_count: 0,
      browser_running: false,
      essential_cookies: ["hatch_sess"],
      base_url: `${origin}/v1`,
      cloud_mode: true,
      gui_available: false,
      config: { site: "https://muse.ai/", public_base: origin },
    });
  }

  if (method === "GET" && path === "/accounts") {
    const all = await getAllAccounts(db);
    return jsonResp({ accounts: all.map(publicAccount), stats: computeStats(all) });
  }

  if (method === "GET" && path === "/apikey") {
    return jsonResp({
      api_key: String(env.MUSE2API_KEY || ""),
      base_url: `${origin}/v1`,
      models_url: `${origin}/v1/models`,
      media_url: `${origin}/v1/media/{name}`,
    });
  }

  if (method === "GET" && path === "/network-info") {
    const urls = [{ label: "Cloudflare 全球 HTTPS 云端地址", url: `${origin}/admin`, kind: "public" }];
    return jsonResp({
      host: "0.0.0.0",
      port: 443,
      lan_enabled: true,
      lan_ips: [],
      tailscale: { installed: false, running: false, ip: "", dns: "" },
      public_base: origin,
      urls,
    });
  }

  if (method === "GET" && path === "/tasks") {
    return jsonResp({ tasks: [], counts: { total: 0, active: 0, completed: 0, failed: 0, image: 0, video: 0 } });
  }
  if (method === "GET" && path === "/media") {
    return jsonResp({ media: [], count: 0, total_bytes: 0, image_count: 0, video_count: 0 });
  }
  if (method === "GET" && path === "/browsers") return jsonResp({ browsers: {} });
  if (method === "GET" && path === "/subkeys") return jsonResp({ subkeys: [] });
  if (method === "GET" && path === "/snapshots") return jsonResp({ snapshots: [] });
  if (method === "GET" && path === "/alerts/config") {
    return jsonResp({
      enabled: false, bark_url: "", telegram_bot_token: "", telegram_chat_id: "",
      webhook_url: "", min_healthy_accounts: 2, daily_patrol_enabled: false,
      daily_patrol_hour: 4, patrol_interval_sec: 25, last_patrol_date: "", last_patrol_summary: "",
    });
  }
  if (method === "GET" && path === "/api-overview") {
    return jsonResp({
      base_url: `${origin}/v1`,
      models: [{ id: "muse-spark" }, { id: "muse-image" }, { id: "muse-video" }],
      active_account_id: null,
      max_concurrency: 1,
      antiban: {
        browser_mutex: true,
        human_delay_min: 3,
        human_delay_max: 6,
        max_calls_per_hour: 30,
        cooldown_threshold: 2,
        cooldown_minutes: 30,
        skip_warmup_api: true,
        preflight_ip_check: true,
        macos_notifications: true,
      },
      telemetry: { total: 0, ok: 0, error: 0, success_rate: 100, avg_ms: 0, recent: [] },
      queue: { active: 0, queued: 0, completed: 0, failed: 0, total: 0 },
    });
  }
  if (method === "GET" && path === "/antiban/audit") {
    const all = await getAllAccounts(db);
    const logged = all.filter((a) => a.cookies && Object.keys(a.cookies).length > 0 && a.enabled !== false);
    return jsonResp({
      score: 90,
      risk_count: 0,
      high_count: 0,
      medium_count: 0,
      logged_count: logged.length,
      open_browser_count: 0,
      findings: [],
    });
  }
  if (method === "GET" && path === "/active-account") {
    return jsonResp({ active_account_id: null, active_label: null, mode: "auto" });
  }

  // ---------- 卡密预览与免登录入库 ----------
  if (method === "POST" && path === "/accounts/cards/preview") {
    const body = await readJsonBody(request);
    const parsed = parseAccountCards(body.content || "");
    const existingAll = await getAllAccounts(db);
    const emailMap = new Map(existingAll.filter((a) => a.email).map((a) => [a.email, a]));

    const previewEntries = [];
    for (const item of parsed.entries) {
      const existing = item.email ? emailMap.get(item.email) : null;
      const totp = item.totp_valid ? await generateTotp(item.totp_secret) : null;
      previewEntries.push({
        email: item.email,
        label: item.label,
        login_type: item.login_type,
        login_type_label: item.login_type_label,
        has_password: Boolean(item.password),
        password_masked: maskSecret(item.password || ""),
        has_totp: Boolean(item.totp_secret),
        totp_valid: Boolean(item.totp_valid),
        totp_code: totp ? totp.code : "",
        totp_url: item.totp_url || "",
        verify_url: item.verify_url || "",
        region_hint: item.region_hint || "",
        login_notes: item.login_notes || "",
        remark: item.remark || "",
        proxy_url: item.proxy_url || "",
        exists: Boolean(existing),
        existing_id: existing ? existing.id : null,
      });
    }
    return jsonResp({
      entries: previewEntries,
      count: previewEntries.length,
      skipped: parsed.skipped,
      skipped_count: parsed.skipped.length,
      noise_stripped_chars: parsed.noise_stripped_chars,
      format_hint: parsed.format_hint,
    });
  }

  if (method === "POST" && path === "/accounts/cards/import") {
    const body = await readJsonBody(request);
    const skipExisting = body.skip_existing !== false;
    const overwriteExisting = Boolean(body.overwrite_existing);
    let rawEntries = [];
    let parseSkipped = [];
    let noiseStripped = 0;

    if (Array.isArray(body.entries) && body.entries.length) {
      rawEntries = body.entries;
    } else if (String(body.content || "").trim()) {
      const parsed = parseAccountCards(body.content);
      rawEntries = parsed.entries;
      parseSkipped = parsed.skipped;
      noiseStripped = parsed.noise_stripped_chars;
    } else {
      return errResp("请输入账号信息或粘贴卡密内容", 400);
    }

    if (!rawEntries.length) {
      return errResp("未识别出有效账号（至少需包含邮箱、密码或接码链接之一）", 400);
    }

    const added = [];
    const updated = [];
    const skipped = [...parseSkipped];

    for (const item of rawEntries) {
      const email = String(item.email || "").trim().toLowerCase();
      const label = String(item.label || email || "未命名账号").trim();
      const password = String(item.password || "");
      const totpRaw = String(item.totp_secret || "").trim();
      const totpSecret = normalizeTotpSecret(totpRaw) || totpRaw;
      const totpUrl = String(item.totp_url || "").trim();
      const verifyUrl = String(item.verify_url || "").trim();
      const regionHint = String(item.region_hint || "").trim().toUpperCase();
      const loginNotes = String(item.login_notes || "").trim().slice(0, 200);
      const remark = String(item.remark || body.remark || "").trim();
      const color = String(item.color || body.color || "").trim();
      let loginType = String(item.login_type || "").trim();
      if (!loginType) {
        if (totpSecret) loginType = "password_2fa";
        else if (password && verifyUrl) loginType = "password_otp";
        else if (password) loginType = "password";
        else loginType = "email_otp";
      }

      if (!(email || verifyUrl || password)) {
        skipped.push({ label, reason: "缺少邮箱、密码或接码链接" });
        continue;
      }

      const existing = email ? await getAccountByEmail(db, email) : null;
      if (existing) {
        if (overwriteExisting) {
          existing.login_type = loginType;
          existing.login_notes = loginNotes || existing.login_notes;
          existing.region_hint = regionHint || existing.region_hint;
          if (password) existing.password = password;
          if (totpSecret) existing.totp_secret = totpSecret;
          if (totpUrl) existing.totp_url = totpUrl;
          if (verifyUrl) existing.verify_url = verifyUrl;
          if (remark) existing.remark = remark;
          if (color) existing.color = color;
          if (item.proxy_url) existing.proxy = parseProxyInput(item.proxy_url);
          existing.updated_at = Math.floor(Date.now() / 1000);
          await saveAccount(db, existing);
          updated.push({ id: existing.id, label: existing.label, email: existing.email });
          continue;
        }
        if (skipExisting) {
          skipped.push({ label, email, reason: "该邮箱账号已存在" });
          continue;
        }
      }

      const acc = await addAccount(db, {
        cookies: {},
        label,
        remark,
        color,
        email,
        login_type: loginType,
        password,
        totp_secret: totpSecret,
        totp_url: totpUrl,
        verify_url: verifyUrl,
        region_hint: regionHint,
        login_notes: loginNotes,
        proxy: item.proxy_url ? parseProxyInput(item.proxy_url) : {},
      });
      added.push({ id: acc.id, label: acc.label, email: acc.email, login_type: acc.login_type, pending: true });
    }

    return jsonResp({
      added,
      updated,
      skipped,
      count: added.length,
      updated_count: updated.length,
      skipped_count: skipped.length,
      noise_stripped_chars: noiseStripped,
    });
  }

  // ---------- 批量 TOTP / 批量管理 / 卡密导出 ----------
  if (method === "GET" && path === "/accounts/totp-all") {
    const all = await getAllAccounts(db);
    const now = Date.now() / 1000;
    const codes = {};
    for (const a of all) {
      if (!a.totp_secret) continue;
      const t = await generateTotp(a.totp_secret, now);
      if (t) codes[a.id] = t;
    }
    return jsonResp({ codes, server_time: Math.floor(now) });
  }

  if (method === "POST" && path === "/accounts/batch") {
    const body = await readJsonBody(request);
    const ids = Array.isArray(body.ids) ? body.ids : [];
    const action = String(body.action || "").trim();
    if (!ids.length) return errResp("请先勾选至少一个账号", 400);

    let sharedProxyCfg = null;
    if (action === "assign_shared_proxy") {
      const srcId = String(body.source_account_id || "").trim();
      if (srcId) {
        const srcAcc = await getAccountById(db, srcId);
        if (!srcAcc || !srcAcc.proxy || !srcAcc.proxy.server) {
          return errResp("所选来源账号尚未配置独立代理", 400);
        }
        sharedProxyCfg = { ...srcAcc.proxy };
      } else if (typeof body.proxy === "string" && body.proxy.trim()) {
        sharedProxyCfg = parseProxyInput({ server: body.proxy.trim() });
      } else if (body.proxy && typeof body.proxy === "object" && String(body.proxy.server || "").trim()) {
        sharedProxyCfg = parseProxyInput(body.proxy);
      } else {
        return errResp("请输入一条代理地址或选择已有代理", 400);
      }
    }
    const proxyList = action === "assign_proxies"
      ? (Array.isArray(body.proxies)
        ? body.proxies.map(x => String(x || "").trim()).filter(Boolean)
        : String(body.proxies || "").split(/\r?\n/).map(s => s.trim()).filter(Boolean))
      : [];

    let affected = 0;
    const now = Math.floor(Date.now() / 1000);
    for (let idx = 0; idx < ids.length; idx++) {
      const id = ids[idx];
      if (action === "delete") {
        if (await deleteAccount(db, id)) affected += 1;
      } else {
        const acc = await getAccountById(db, id);
        if (!acc) continue;
        if (action === "enable") acc.enabled = true;
        else if (action === "disable") acc.enabled = false;
        else if (action === "set_allow_api") acc.allow_api = Boolean(body.allow_api ?? true);
        else if (action === "assign_shared_proxy") {
          acc.proxy = { ...sharedProxyCfg };
          acc.proxy_status = body.proxy_status && body.proxy_status.proxy_reachable ? { ...body.proxy_status } : {};
          acc.note = `已绑定共用独立代理 (${sharedProxyCfg.server})`;
        } else if (action === "assign_proxies") {
          if (idx >= proxyList.length) break;
          acc.proxy = parseProxyInput({ server: proxyList[idx] });
          acc.proxy_status = {};
          acc.note = "已批量绑定独立代理";
        } else if (action === "clear_proxy") {
          acc.proxy = {};
          acc.proxy_status = {};
          acc.note = "已移除独立代理，恢复默认网络";
        } else if (action === "tag") {
          if (body.remark !== undefined && String(body.remark).trim() !== "") acc.remark = String(body.remark).trim();
          if (body.region_hint !== undefined && String(body.region_hint).trim() !== "") acc.region_hint = String(body.region_hint).trim().toUpperCase();
          if (body.color !== undefined && String(body.color) !== "__keep__") acc.color = String(body.color);
        } else {
          return errResp(`不支持的批量操作: ${action}`, 400);
        }
        acc.updated_at = now;
        await saveAccount(db, acc);
        affected += 1;
      }
    }
    return jsonResp({ ok: true, action, affected });
  }

  if (method === "POST" && path === "/accounts/export-cards") {
    const body = await readJsonBody(request);
    const idSet = new Set(Array.isArray(body.ids) ? body.ids : []);
    const all = await getAllAccounts(db);
    const lines = [];
    for (const a of all) {
      if (idSet.size && !idSet.has(a.id)) continue;
      const parts = [a.email || a.label || a.id];
      if (a.password) parts.push(`密码：${a.password}`);
      if (a.totp_secret) parts.push(`2FA密钥：${a.totp_secret}`);
      if (a.verify_url) parts.push(`接码链接：${a.verify_url}`);
      if (a.region_hint) parts.push(`节点：${a.region_hint}`);
      if (a.remark) parts.push(`备注：${a.remark}`);
      lines.push(parts.join("----"));
    }
    return jsonResp({ count: lines.length, text: lines.join("\n") });
  }

  // ---------- 备份导出与恢复 ----------
  if (method === "GET" && path === "/export") {
    const all = await getAllAccounts(db);
    const items = all.map((a) => ({
      label: a.label,
      remark: a.remark || "",
      color: a.color || "",
      email: a.email || "",
      login_type: a.login_type || "",
      password: a.password || "",
      totp_secret: a.totp_secret || "",
      totp_url: a.totp_url || "",
      verify_url: a.verify_url || "",
      region_hint: a.region_hint || "",
      login_notes: a.login_notes || "",
      cookies: a.cookies || {},
      cookies_exp: a.cookies_exp || {},
      note: a.note || "",
      enabled: a.enabled !== false,
    }));
    const bodyStr = JSON.stringify({ version: 1, exported_at: Math.floor(Date.now() / 1000), accounts: items }, null, 2);
    return new Response(bodyStr, {
      headers: {
        "Content-Type": "application/json; charset=utf-8",
        "Cache-Control": "no-store",
        "Content-Disposition": 'attachment; filename="muse-accounts-export.json"',
      },
    });
  }

  if (method === "POST" && (path === "/import" || path === "/import/preview")) {
    const body = await readJsonBody(request);
    const content = String(body.content || "").trim();
    const isPreview = path === "/import/preview";
    let items = [];
    let formatHint = "Cookie 文本";

    if (content.startsWith("{") || content.startsWith("[")) {
      try {
        const parsed = JSON.parse(content);
        const arr = Array.isArray(parsed) ? parsed : Array.isArray(parsed?.accounts) ? parsed.accounts : null;
        if (arr) {
          formatHint = "Muse Hub 备份 JSON";
          items = arr.filter((x) => x && typeof x === "object");
        }
      } catch { /* ignore */ }
    }
    if (!items.length) {
      const cookies = parseCookieText(content);
      if (Object.keys(cookies).length) {
        items = [{ label: body.label || "", cookies, cookies_exp: {} }];
      }
    }

    if (isPreview) {
      const entries = items.map((it) => {
        const c = it.cookies || {};
        const names = Object.keys(c).sort();
        return {
          label: it.label || it.email || "",
          cookies: c,
          cookie_count: names.length,
          cookie_names: names,
          missing: names.length && !c.hatch_sess ? ["hatch_sess"] : [],
        };
      });
      return jsonResp({ entries, count: entries.length, format_hint: formatHint });
    }

    if (!items.length) return errResp("没解析出可导入的账号或 Cookie", 400);
    const res = await mergeSyncSnapshot(db, items, {});
    return jsonResp({
      added: [],
      skipped: [],
      count: res.added + res.updated,
      skipped_count: Math.max(0, items.length - res.added - res.updated),
    });
  }

  // ---------- 跨端双向同步协议 ----------
  if (method === "GET" && path === "/sync/export") {
    return jsonResp(await exportSyncSnapshot(db));
  }

  if (method === "POST" && path === "/sync/merge") {
    const body = await readJsonBody(request);
    if (!Array.isArray(body.accounts)) return errResp("accounts 必须是列表", 400);
    const localCfg = (await getSetting(db, "remote_sync", {})) || {};
    const localAllow = Boolean(localCfg.include_proxy);
    const includeProxy = localAllow && (body.include_proxy !== undefined ? Boolean(body.include_proxy) : true);
    const summary = await mergeSyncSnapshot(db, body.accounts, body.deleted || {}, { includeProxy });
    const snapshot = await exportSyncSnapshot(db);
    return jsonResp({ ok: true, summary, snapshot });
  }

  if (method === "GET" && path === "/sync/config") {
    const cfg = (await getSetting(db, "remote_sync", {})) || {};
    return jsonResp({
      remote_url: cfg.remote_url || "",
      has_key: Boolean(cfg.remote_key),
      auto_sync: Boolean(cfg.auto_sync),
      include_proxy: Boolean(cfg.include_proxy),
      last_sync_at: cfg.last_sync_at || null,
      last_result: cfg.last_result || "",
    });
  }

  if (method === "PUT" && path === "/sync/config") {
    const body = await readJsonBody(request);
    const prev = (await getSetting(db, "remote_sync", {})) || {};
    const remoteUrl = String(body.remote_url || "").trim().replace(/\/+$/, "");
    const keyIn = body.remote_key;
    const resolvedKey =
      keyIn === undefined || keyIn === ""
        ? remoteUrl === prev.remote_url ? prev.remote_key || "" : ""
        : String(keyIn).trim();
    const autoSync = "auto_sync" in body ? Boolean(body.auto_sync) : Boolean(prev.auto_sync);
    const includeProxy = "include_proxy" in body ? Boolean(body.include_proxy) : Boolean(prev.include_proxy);
    await setSetting(db, "remote_sync", {
      remote_url: remoteUrl,
      remote_key: resolvedKey,
      auto_sync: autoSync,
      include_proxy: includeProxy,
      last_sync_at: prev.last_sync_at || null,
      last_result: prev.last_result || "",
    });
    return jsonResp({ ok: true, remote_url: remoteUrl, has_key: Boolean(resolvedKey), auto_sync: autoSync, include_proxy: includeProxy });
  }

  if (method === "POST" && path === "/sync/remote") {
    const body = await readJsonBody(request);
    const cfg = (await getSetting(db, "remote_sync", {})) || {};
    const remoteUrl = String(body.remote_url || cfg.remote_url || "").trim().replace(/\/+$/, "");
    const remoteKey = String(body.remote_key || cfg.remote_key || "").trim();
    const includeProxy = "include_proxy" in body ? Boolean(body.include_proxy) : Boolean(cfg.include_proxy);
    if (!remoteUrl) return errResp("请先填写远程 Muse Hub 节点地址", 400);
    if (isPrivateOrLocalHost(remoteUrl)) {
      return errResp("出于 SSRF 安全限制，云端节点禁止同步到本机或私网地址", 400);
    }

    const headers = { "Content-Type": "application/json" };
    if (remoteKey) headers.Authorization = `Bearer ${remoteKey}`;

    let remoteSnap;
    try {
      const r = await fetchWithTimeout(`${remoteUrl}/admin/sync/export`, { headers }, 15000);
      if (r.status >= 300 && r.status < 400) return errResp("远程节点返回重定向，已出于凭据安全拦截", 400);
      if (r.status === 401) return errResp("远程节点密钥验证失败 (401)", 400);
      if (!r.ok) return errResp(`拉取远程节点失败 (HTTP ${r.status})`, 502);
      remoteSnap = await r.json();
    } catch (e) {
      return errResp(`连接远程节点失败: ${e.message}`, 502);
    }

    const localSummary = await mergeSyncSnapshot(db, remoteSnap.accounts || [], remoteSnap.deleted || {}, { includeProxy });
    const mergedSnap = await exportSyncSnapshot(db);
    const pushAccounts = includeProxy
      ? mergedSnap.accounts
      : mergedSnap.accounts.map((a) => {
          const cp = { ...a };
          delete cp.proxy;
          delete cp.proxy_status;
          return cp;
        });

    let pushData = {};
    try {
      const r2 = await fetchWithTimeout(`${remoteUrl}/admin/sync/merge`, {
        method: "POST",
        headers,
        body: JSON.stringify({ accounts: pushAccounts, deleted: mergedSnap.deleted, include_proxy: includeProxy }),
      }, 15000);
      if (r2.status >= 300 && r2.status < 400) return errResp("远程同步接口返回重定向，已拦截", 400);
      if (!r2.ok) return errResp(`回推远端失败 (HTTP ${r2.status})`, 502);
      pushData = await r2.json();
    } catch (e) {
      return errResp(`回推远端失败: ${e.message}`, 502);
    }

    const nowTs = Math.floor(Date.now() / 1000);
    const rs = pushData.summary || {};
    const msg = `同步成功 · 云端(+${localSummary.added}/更新${localSummary.updated}) · 远端(+${rs.added || 0}/更新${rs.updated || 0})${includeProxy ? "" : " · 已保留各端本机代理"}`;
    await setSetting(db, "remote_sync", {
      remote_url: remoteUrl,
      remote_key: remoteKey,
      auto_sync: Boolean(cfg.auto_sync),
      include_proxy: includeProxy,
      last_sync_at: nowTs,
      last_result: msg,
    });
    return jsonResp({ ok: true, local: localSummary, remote: rs, last_sync_at: nowTs, message: msg });
  }

  // ---------- 批量操作（云端支持的元数据与删除） ----------
  if (method === "POST" && path === "/accounts/batch/action") {
    const body = await readJsonBody(request);
    const ids = Array.isArray(body.account_ids) ? body.account_ids : [];
    const action = String(body.action || "").trim();
    if (!ids.length) return errResp("请先勾选至少一个账号", 400);
    let affected = 0;
    const now = Math.floor(Date.now() / 1000);
    for (const id of ids) {
      if (action === "delete") {
        if (await deleteAccount(db, id)) affected += 1;
        continue;
      }
      const acc = await getAccountById(db, id);
      if (!acc) continue;
      if (action === "set_allow_api") acc.allow_api = Boolean(body.value);
      else if (action === "set_enabled") acc.enabled = Boolean(body.value);
      else if (action === "set_color") acc.color = String(body.value || "");
      else if (action === "add_tag") {
        const t = String(body.value || "").trim();
        if (t) acc.tags = [...new Set([...(acc.tags || []), t])].slice(0, 12);
      } else if (action === "clear_tags") {
        acc.tags = [];
      } else if (action === "logout") {
        if (!acc.cookies || !Object.keys(acc.cookies).length) continue;
        acc.cookies = {};
        acc.cookies_exp = {};
        acc.expires_at = null;
        acc.expiry_anchor = null;
        acc.synced_at = null;
        acc.last_keepalive = null;
        acc.first_login_at = null;
        acc.ok = null;
        acc.session_meta = {};
        acc.logged_out_at = now;
        acc.note = "已手动退出登录，转为待登录";
        acc.events = [{ ts: now, kind: "logout", text: "已一键退出登录，转为待登录（保留凭据/指纹/代理）" }, ...(acc.events || [])].slice(0, 15);
      } else {
        return errResp("该批量操作（如自动登录/查额度）请在完整服务端节点或本机客户端执行", 400);
      }
      acc.updated_at = now;
      await saveAccount(db, acc);
      affected += 1;
    }
    return jsonResp({ ok: true, affected });
  }

  // ---------- 单账号操作 /admin/accounts/:id/... ----------
  if (segs[0] === "accounts" && segs.length >= 2) {
    const aid = segs[1];
    const sub = segs.slice(2).join("/");

    if (method === "POST" && sub === "logout") {
      const acc = await getAccountById(db, aid);
      if (!acc) return errResp("账号不存在", 404);
      const now = Math.floor(Date.now() / 1000);
      acc.cookies = {};
      acc.cookies_exp = {};
      acc.expires_at = null;
      acc.expiry_anchor = null;
      acc.synced_at = null;
      acc.last_keepalive = null;
      acc.first_login_at = null;
      acc.ok = null;
      acc.session_meta = {};
      acc.logged_out_at = now;
      acc.note = "已手动退出登录，转为待登录";
      acc.updated_at = now;
      acc.events = [{ ts: now, kind: "logout", text: "已一键退出登录，转为待登录（保留凭据/指纹/代理）" }, ...(acc.events || [])].slice(0, 15);
      await saveAccount(db, acc);
      return jsonResp({
        ok: true,
        id: aid,
        account: publicAccount(acc),
        message: "已退出登录并转为待登录（凭据、指纹与代理配置已保留）",
      });
    }

    if (method === "GET" && sub === "credentials") {
      const acc = await getAccountById(db, aid);
      if (!acc) return errResp("账号不存在", 404);
      const totp = acc.totp_secret ? await generateTotp(acc.totp_secret) : null;
      return jsonResp({
        id: acc.id,
        label: acc.label || "",
        email: acc.email || "",
        login_type: acc.login_type || "email_otp",
        password: acc.password || "",
        totp_secret: acc.totp_secret || "",
        totp,
        totp_url: acc.totp_url || "",
        verify_url: acc.verify_url || "",
        region_hint: acc.region_hint || "",
        login_notes: acc.login_notes || "",
        remark: acc.remark || "",
        pending: !acc.cookies || !Object.keys(acc.cookies).length,
      });
    }

    if (method === "GET" && sub === "totp") {
      const acc = await getAccountById(db, aid);
      if (!acc) return errResp("账号不存在", 404);
      if (!acc.totp_secret) return errResp("该账号未配置 2FA 密钥", 400);
      const totp = await generateTotp(acc.totp_secret);
      if (!totp) return errResp("2FA 密钥格式无效，无法计算验证码", 400);
      return jsonResp({ id: aid, ...totp });
    }

    if (method === "POST" && sub === "fetch-otp") {
      const acc = await getAccountById(db, aid);
      if (!acc) return errResp("账号不存在", 404);
      const targetUrl = (acc.verify_url || "").trim();
      if (!targetUrl || !/^https?:\/\//i.test(targetUrl)) {
        return errResp("该账号未配置有效的收验证码链接", 400);
      }
      if (isPrivateOrLocalHost(targetUrl)) {
        return errResp("出于安全限制，禁止请求本机或内网接码地址", 400);
      }
      try {
        const r = await fetchWithTimeout(targetUrl, {
          headers: { "User-Agent": "Mozilla/5.0 MuseHubCloud/1.0" },
        }, 12000);
        const rawText = (await r.text()).slice(0, 120000);
        let readable = rawText;
        try {
          readable = JSON.stringify(JSON.parse(rawText), null, 2);
        } catch { /* non-json */ }
        const codes = extractOtpCodes(readable);
        const preview = readable.replace(/<[^>]+>/g, " ").replace(/\s+/g, " ").trim().slice(0, 600);
        return jsonResp({
          ok: r.status < 400,
          status_code: r.status,
          primary_code: codes[0] || "",
          codes,
          preview: preview || "(接口返回为空)",
          fetched_at: Math.floor(Date.now() / 1000),
        });
      } catch (e) {
        return errResp(`请求接码链接失败: ${e.message}`, 502);
      }
    }

    if (method === "POST" && sub === "cookies") {
      const acc = await getAccountById(db, aid);
      if (!acc) return errResp("账号不存在", 404);
      const body = await readJsonBody(request);
      const cookies = { ...(body.cookies || {}) };
      if (body.cookie_header) Object.assign(cookies, parseCookieText(body.cookie_header));
      if (!Object.keys(cookies).length) return errResp("未解析到 cookie", 400);
      const now = Math.floor(Date.now() / 1000);
      acc.cookies = cookies;
      acc.cookies_exp = body.expires || {};
      acc.expiry_anchor = now;
      acc.expires_at = accountExpiry(acc.cookies_exp, now);
      acc.ok = null;
      acc.note = "已更新 cookie";
      acc.updated_at = now;
      await saveAccount(db, acc);
      return jsonResp({ ok: true, id: aid, cookie_count: Object.keys(cookies).length, expires_at: acc.expires_at });
    }

    if (method === "PATCH" && sub === "") {
      const acc = await getAccountById(db, aid);
      if (!acc) return errResp("账号不存在", 404);
      const body = await readJsonBody(request);
      if ("label" in body && body.label !== null) acc.label = String(body.label).trim();
      if ("remark" in body && body.remark !== null) acc.remark = String(body.remark).trim();
      if ("color" in body && body.color !== null) acc.color = String(body.color);
      if ("enabled" in body && body.enabled !== null) acc.enabled = Boolean(body.enabled);
      if ("starred" in body && body.starred !== null) acc.starred = Boolean(body.starred);
      if ("allow_api" in body && body.allow_api !== null) acc.allow_api = Boolean(body.allow_api);
      if ("tags" in body && body.tags !== null) {
        const rawTags = Array.isArray(body.tags) ? body.tags : String(body.tags || "").replace(/，/g, ",").split(",");
        acc.tags = [...new Set(rawTags.map((x) => String(x || "").trim()).filter((x) => x && x.length <= 24))].slice(0, 12);
      }
      if ("email" in body && body.email !== null) acc.email = String(body.email).trim().toLowerCase();
      if ("login_type" in body && body.login_type !== null) acc.login_type = String(body.login_type).trim();
      if ("password" in body && body.password !== null) acc.password = String(body.password);
      if ("totp_secret" in body && body.totp_secret !== null) {
        const raw = String(body.totp_secret).trim();
        acc.totp_secret = raw ? normalizeTotpSecret(raw) || raw : "";
      }
      if ("totp_url" in body && body.totp_url !== null) acc.totp_url = String(body.totp_url).trim();
      if ("verify_url" in body && body.verify_url !== null) acc.verify_url = String(body.verify_url).trim();
      if ("region_hint" in body && body.region_hint !== null) acc.region_hint = String(body.region_hint).trim().toUpperCase();
      if ("login_notes" in body && body.login_notes !== null) acc.login_notes = String(body.login_notes).trim();
      if ("proxy" in body) {
        if (!body.proxy) {
          acc.proxy = {};
        } else {
          const prev = acc.proxy || {};
          const next = parseProxyInput(body.proxy);
          if (!next.password && next.server === prev.server && next.username === (prev.username || "")) {
            next.password = prev.password || "";
          }
          acc.proxy = next;
        }
      }
      acc.updated_at = Math.floor(Date.now() / 1000);
      await saveAccount(db, acc);
      return jsonResp(publicAccount(acc));
    }

    if (method === "DELETE" && sub === "") {
      const ok = await deleteAccount(db, aid);
      if (!ok) return errResp("账号不存在", 404);
      return jsonResp({ deleted: true, id: aid });
    }
  }

  // ---------- 仅本机 / Linux 服务器可用的浏览器与网关操作提示 ----------
  return errResp(
    "该操作依赖本机或 Linux 服务器的 Chrome 浏览器与代理探测能力，请在本地桌面端或 Linux 云端节点的 Muse Hub 中执行（Cloudflare 云端版负责 7×24 全球账号管理、2FA 算码、一键收码、代理配置与多端双向同步）",
    400,
  );
}
