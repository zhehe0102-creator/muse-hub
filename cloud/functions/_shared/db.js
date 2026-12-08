/**
 * Cloudflare D1 存储层（与本地 store.py 100% 数据协议互通）
 */

const VML_TTL = 2 * 86400;

function safeJson(str, fallback) {
  if (!str) return fallback;
  try {
    const val = JSON.parse(str);
    return val ?? fallback;
  } catch {
    return fallback;
  }
}

function isPos(v) {
  const n = Number(v);
  return Number.isFinite(n) && n > 0;
}

export function accountExpiry(cookiesExp, baseTs) {
  const ce = cookiesExp || {};
  if (isPos(ce.hatch_vml)) return Math.floor(Number(ce.hatch_vml));
  if (isPos(baseTs)) return Math.floor(Number(baseTs)) + VML_TTL;
  const vals = Object.values(ce).map(Number).filter((x) => Number.isFinite(x) && x > 0);
  return vals.length ? Math.floor(Math.min(...vals)) : null;
}

export function publicProxy(proxy) {
  if (!proxy || !proxy.server) return null;
  return {
    server: proxy.server,
    username: proxy.username || "",
    has_password: Boolean(proxy.password),
  };
}

export function rowToAccount(row) {
  if (!row) return null;
  const cookies = safeJson(row.cookies_json, {});
  const cookiesExp = safeJson(row.cookies_exp_json, {});
  const okVal = row.ok === null || row.ok === undefined ? null : Boolean(row.ok);
  const rawMeta = safeJson(row.session_meta_json, {});
  const ext = rawMeta && typeof rawMeta.__ext === "object" && rawMeta.__ext ? rawMeta.__ext : {};
  const cleanMeta = { ...rawMeta };
  delete cleanMeta.__ext;
  return {
    id: row.id,
    email: row.email || "",
    label: row.label || row.email || row.id,
    login_type: row.login_type || (Object.keys(cookies).length ? "cookie" : "email_otp"),
    password: row.password || "",
    totp_secret: row.totp_secret || "",
    totp_url: row.totp_url || "",
    verify_url: row.verify_url || "",
    region_hint: row.region_hint || "",
    login_notes: row.login_notes || "",
    remark: row.remark || "",
    color: row.color || "",
    starred: Boolean(row.starred),
    enabled: row.enabled !== 0,
    allow_api: ext.allow_api !== undefined ? ext.allow_api !== false : true,
    first_login_at: ext.first_login_at ?? null,
    fingerprint: ext.fingerprint && typeof ext.fingerprint === "object" ? ext.fingerprint : null,
    cooldown_until: Number(ext.cooldown_until || 0),
    cooldown_reason: String(ext.cooldown_reason || ""),
    fail_streak: Number(ext.fail_streak || 0),
    events: Array.isArray(ext.events) ? ext.events : [],
    tags: Array.isArray(ext.tags) ? ext.tags : [],
    logged_out_at: ext.logged_out_at ?? null,
    ok: okVal,
    note: row.note || "",
    created_at: row.created_at || 0,
    updated_at: row.updated_at || row.created_at || 0,
    last_used: row.last_used ?? null,
    last_keepalive: row.last_keepalive ?? null,
    checked_at: row.checked_at ?? null,
    synced_at: row.synced_at ?? null,
    use_count: row.use_count || 0,
    expires_at: row.expires_at ?? null,
    expiry_anchor: row.expiry_anchor ?? null,
    cookies,
    cookies_exp: cookiesExp,
    proxy: safeJson(row.proxy_json, {}),
    proxy_status: safeJson(row.proxy_status_json, {}),
    quota: safeJson(row.quota_json, {}),
    invite: safeJson(row.invite_json, {}),
    session_meta: cleanMeta,
  };
}

export function publicAccount(acc) {
  const cookies = acc.cookies || {};
  const hasCookies = Object.keys(cookies).length > 0;
  const ce = acc.cookies_exp || {};
  const expiresAt = hasCookies
    ? (isPos(ce.hatch_vml) ? Math.floor(Number(ce.hatch_vml)) : acc.expires_at)
    : null;
  const sessionExpiresAt = hasCookies && isPos(ce.hatch_sess)
    ? Math.floor(Number(ce.hatch_sess))
    : null;
  const meta = acc.session_meta || {};
  const allowApi = acc.allow_api !== undefined ? acc.allow_api !== false : (meta._allow_api !== false);
  const fpId = (acc.fingerprint && acc.fingerprint.fp_id) || meta._fp_id || ("FP-" + String(acc.id || "000000").slice(0, 6).toUpperCase());
  const hasProxy = Boolean(acc.proxy && acc.proxy.server);
  return {
    id: acc.id,
    label: acc.label || acc.email || acc.id,
    email: acc.email || "",
    login_type: acc.login_type || (hasCookies ? "cookie" : "email_otp"),
    verify_url: acc.verify_url || "",
    totp_url: acc.totp_url || "",
    region_hint: acc.region_hint || "",
    login_notes: acc.login_notes || "",
    remark: acc.remark || "",
    color: acc.color || "",
    starred: Boolean(acc.starred),
    enabled: acc.enabled !== false,
    allow_api: allowApi,
    first_login_at: acc.first_login_at ?? null,
    cooldown_until: Number(acc.cooldown_until || 0),
    cooldown_active: Number(acc.cooldown_until || 0) > Math.floor(Date.now() / 1000),
    cooldown_reason: String(acc.cooldown_reason || ""),
    fail_streak: Number(acc.fail_streak || 0),
    events: Array.isArray(acc.events) ? acc.events.slice(0, 15) : [],
    tags: Array.isArray(acc.tags) ? acc.tags : [],
    ok: acc.ok ?? null,
    note: acc.note || "",
    created_at: acc.created_at || 0,
    updated_at: acc.updated_at || 0,
    last_used: acc.last_used ?? null,
    last_keepalive: acc.last_keepalive ?? null,
    checked_at: acc.checked_at ?? null,
    synced_at: acc.synced_at ?? null,
    use_count: acc.use_count || 0,
    expires_at: expiresAt,
    session_expires_at: sessionExpiresAt,
    expires_estimated: hasCookies && !isPos(ce.hatch_vml),
    cookie_count: Object.keys(cookies).length,
    essential_ok: hasCookies && Boolean(cookies.hatch_sess),
    pending: !hasCookies,
    has_password: Boolean(acc.password),
    has_totp: Boolean(acc.totp_secret),
    proxy: publicProxy(acc.proxy),
    proxy_status: acc.proxy_status || {},
    quota: acc.quota || {},
    invite: acc.invite || {},
    session_meta: meta,
    fingerprint: { fp_id: fpId, region: acc.region_hint || "US" },
    isolation: {
      level: hasProxy ? "high" : "medium",
      label: hasProxy ? "云端记录 · 独立代理" : "云端记录 · 本地指纹",
      fp_id: fpId,
      proxy_configured: hasProxy,
    },
    active: false,
    profile_exists: false,
  };
}

export function computeStats(accounts) {
  const now = Math.floor(Date.now() / 1000);
  const total = accounts.length;
  let enabled = 0;
  let pending = 0;
  let healthy = 0;
  let error = 0;
  let expiring = 0;
  let expired = 0;

  for (const a of accounts) {
    const hasCookies = a.cookies && Object.keys(a.cookies).length > 0;
    const isEn = a.enabled !== false;
    if (isEn) enabled += 1;
    if (!hasCookies) pending += 1;
    if (isEn && hasCookies && a.ok === true) healthy += 1;
    if (isEn && hasCookies && a.ok === false) error += 1;
    if (isEn && hasCookies && a.expires_at) {
      if (a.expires_at <= now) expired += 1;
      if (a.expires_at - now < 3 * 86400) expiring += 1;
    }
  }
  return { total, enabled, disabled: total - enabled, pending, healthy, error, expiring, expired };
}

export async function getSetting(db, key, fallback = null) {
  const row = await db.prepare("SELECT v FROM kv_settings WHERE k = ?").bind(key).first();
  if (!row) return fallback;
  return safeJson(row.v, fallback);
}

export async function setSetting(db, key, val) {
  await db
    .prepare("INSERT INTO kv_settings (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v")
    .bind(key, JSON.stringify(val ?? {}))
    .run();
}

export async function getAllAccounts(db) {
  const { results } = await db.prepare("SELECT * FROM accounts ORDER BY created_at ASC").all();
  return (results || []).map(rowToAccount);
}

export async function getAccountById(db, id) {
  const row = await db.prepare("SELECT * FROM accounts WHERE id = ?").bind(id).first();
  return rowToAccount(row);
}

export async function getAccountByEmail(db, email) {
  const norm = (email || "").trim().toLowerCase();
  if (!norm) return null;
  const row = await db.prepare("SELECT * FROM accounts WHERE email = ?").bind(norm).first();
  return rowToAccount(row);
}

export async function saveAccount(db, acc) {
  const okInt = acc.ok === true ? 1 : acc.ok === false ? 0 : null;
  await db
    .prepare(`
      INSERT INTO accounts (
        id, email, label, login_type, password, totp_secret, totp_url, verify_url,
        region_hint, login_notes, remark, color, starred, enabled, ok, note,
        created_at, updated_at, last_used, last_keepalive, checked_at, synced_at,
        use_count, expires_at, expiry_anchor,
        cookies_json, cookies_exp_json, proxy_json, proxy_status_json,
        quota_json, invite_json, session_meta_json
      ) VALUES (
        ?, ?, ?, ?, ?, ?, ?, ?,
        ?, ?, ?, ?, ?, ?, ?, ?,
        ?, ?, ?, ?, ?, ?,
        ?, ?, ?,
        ?, ?, ?, ?,
        ?, ?, ?
      )
      ON CONFLICT(id) DO UPDATE SET
        email = excluded.email,
        label = excluded.label,
        login_type = excluded.login_type,
        password = excluded.password,
        totp_secret = excluded.totp_secret,
        totp_url = excluded.totp_url,
        verify_url = excluded.verify_url,
        region_hint = excluded.region_hint,
        login_notes = excluded.login_notes,
        remark = excluded.remark,
        color = excluded.color,
        starred = excluded.starred,
        enabled = excluded.enabled,
        ok = excluded.ok,
        note = excluded.note,
        created_at = excluded.created_at,
        updated_at = excluded.updated_at,
        last_used = excluded.last_used,
        last_keepalive = excluded.last_keepalive,
        checked_at = excluded.checked_at,
        synced_at = excluded.synced_at,
        use_count = excluded.use_count,
        expires_at = excluded.expires_at,
        expiry_anchor = excluded.expiry_anchor,
        cookies_json = excluded.cookies_json,
        cookies_exp_json = excluded.cookies_exp_json,
        proxy_json = excluded.proxy_json,
        proxy_status_json = excluded.proxy_status_json,
        quota_json = excluded.quota_json,
        invite_json = excluded.invite_json,
        session_meta_json = excluded.session_meta_json
    `)
    .bind(
      acc.id,
      (acc.email || "").trim().toLowerCase(),
      acc.label || acc.email || acc.id,
      acc.login_type || "email_otp",
      acc.password || "",
      acc.totp_secret || "",
      (acc.totp_url || "").trim(),
      (acc.verify_url || "").trim(),
      (acc.region_hint || "").trim().toUpperCase(),
      (acc.login_notes || "").trim(),
      acc.remark || "",
      acc.color || "",
      acc.starred ? 1 : 0,
      acc.enabled === false ? 0 : 1,
      okInt,
      acc.note || "",
      acc.created_at || Math.floor(Date.now() / 1000),
      acc.updated_at || Math.floor(Date.now() / 1000),
      acc.last_used ?? null,
      acc.last_keepalive ?? null,
      acc.checked_at ?? null,
      acc.synced_at ?? null,
      acc.use_count || 0,
      acc.expires_at ?? null,
      acc.expiry_anchor ?? null,
      JSON.stringify(acc.cookies || {}),
      JSON.stringify(acc.cookies_exp || {}),
      JSON.stringify(acc.proxy || {}),
      JSON.stringify(acc.proxy_status || {}),
      JSON.stringify(acc.quota || {}),
      JSON.stringify(acc.invite || {}),
      JSON.stringify({
        ...(acc.session_meta && typeof acc.session_meta === "object" ? acc.session_meta : {}),
        __ext: {
          allow_api: acc.allow_api !== false,
          first_login_at: acc.first_login_at ?? null,
          fingerprint: acc.fingerprint && typeof acc.fingerprint === "object" ? acc.fingerprint : null,
          cooldown_until: Number(acc.cooldown_until || 0),
          cooldown_reason: String(acc.cooldown_reason || ""),
          fail_streak: Number(acc.fail_streak || 0),
          events: Array.isArray(acc.events) ? acc.events.slice(0, 15) : [],
          tags: Array.isArray(acc.tags) ? acc.tags : [],
          logged_out_at: acc.logged_out_at ?? null,
        },
      }),
    )
    .run();
  return acc;
}

export function newAccountId() {
  return crypto.randomUUID().replace(/-/g, "").slice(0, 12);
}

export async function addAccount(db, fields) {
  const now = Math.floor(Date.now() / 1000);
  const cookies = fields.cookies && typeof fields.cookies === "object" ? fields.cookies : {};
  const cookiesExp = fields.cookies_exp && typeof fields.cookies_exp === "object" ? fields.cookies_exp : {};
  const hasCookies = Object.keys(cookies).length > 0;
  const email = (fields.email || "").trim().toLowerCase();
  const id = fields.id || newAccountId();
  const loginType =
    (fields.login_type || "").trim() ||
    (hasCookies ? "cookie" : fields.totp_secret ? "password_2fa" : fields.password ? "password" : "email_otp");

  const acc = {
    id,
    email,
    label: (fields.label || "").trim() || email || id,
    login_type: loginType,
    password: fields.password || "",
    totp_secret: fields.totp_secret || "",
    totp_url: (fields.totp_url || "").trim(),
    verify_url: (fields.verify_url || "").trim(),
    region_hint: (fields.region_hint || "").trim().toUpperCase(),
    login_notes: (fields.login_notes || "").trim(),
    remark: fields.remark || "",
    color: fields.color || "",
    starred: Boolean(fields.starred),
    enabled: fields.enabled !== false,
    ok: fields.ok ?? null,
    note: fields.note || "",
    created_at: fields.created_at || now,
    updated_at: fields.updated_at || now,
    last_used: fields.last_used ?? null,
    last_keepalive: fields.last_keepalive ?? null,
    checked_at: fields.checked_at ?? null,
    synced_at: fields.synced_at ?? null,
    use_count: fields.use_count || 0,
    expires_at: hasCookies ? (fields.expires_at ?? accountExpiry(cookiesExp, now)) : null,
    expiry_anchor: fields.expiry_anchor ?? null,
    cookies,
    cookies_exp: cookiesExp,
    proxy: fields.proxy || {},
    proxy_status: fields.proxy_status || {},
    quota: fields.quota || {},
    invite: fields.invite || {},
    session_meta: fields.session_meta || {},
  };

  await saveAccount(db, acc);

  // 如果之前删过同 ID/邮箱，清理软删除标记
  const deleted = (await getSetting(db, "deleted_accounts", {})) || {};
  let dirty = false;
  if (deleted[id]) { delete deleted[id]; dirty = true; }
  if (email && deleted[`email:${email}`]) { delete deleted[`email:${email}`]; dirty = true; }
  if (dirty) await setSetting(db, "deleted_accounts", deleted);

  return acc;
}

export async function deleteAccount(db, id) {
  const existing = await getAccountById(db, id);
  if (!existing) return false;
  await db.prepare("DELETE FROM accounts WHERE id = ?").bind(id).run();
  const now = Math.floor(Date.now() / 1000);
  const deleted = (await getSetting(db, "deleted_accounts", {})) || {};
  deleted[id] = now;
  if (existing.email) deleted[`email:${existing.email}`] = now;
  const entries = Object.entries(deleted);
  if (entries.length > 500) {
    entries.sort((a, b) => Number(b[1]) - Number(a[1]));
    await setSetting(db, "deleted_accounts", Object.fromEntries(entries.slice(0, 500)));
  } else {
    await setSetting(db, "deleted_accounts", deleted);
  }
  return true;
}

function cookieFreshness(acc) {
  if (!acc || !acc.cookies || !Object.keys(acc.cookies).length) return 0;
  return Math.max(
    Number(acc.synced_at || 0),
    Number(acc.last_keepalive || 0),
    Number(acc.expiry_anchor || 0),
    Number(acc.checked_at || 0),
    Number(acc.updated_at || 0),
    Number(acc.created_at || 0),
    1,
  );
}

function accountUpdatedTs(acc) {
  return Math.max(
    Number(acc.updated_at || 0),
    Number(acc.checked_at || 0),
    Number(acc.synced_at || 0),
    Number(acc.created_at || 0),
  );
}

export async function exportSyncSnapshot(db) {
  const accounts = await getAllAccounts(db);
  const deleted = (await getSetting(db, "deleted_accounts", {})) || {};
  return {
    version: 2,
    exported_at: Math.floor(Date.now() / 1000),
    accounts,
    deleted,
  };
}

export async function mergeSyncSnapshot(db, remoteAccounts, remoteDeleted, { includeProxy = false } = {}) {
  const metaKeys = [
    "label", "remark", "color", "enabled", "starred", "allow_api", "first_login_at", "tags",
    "email", "login_type", "password", "totp_secret", "totp_url", "verify_url",
    "region_hint", "login_notes", "fingerprint", "invite",
    "cooldown_until", "cooldown_reason", "fail_streak", "events",
    ...(includeProxy ? ["proxy", "proxy_status"] : []),
  ];
  const quotaTs = (acc) => {
    const q = acc && acc.quota && typeof acc.quota === "object" ? acc.quota : null;
    if (!q || !Object.keys(q).length) return 0;
    const ts = Math.max(Number(q.checked_at || 0), Number(q.updated_at || 0));
    if (ts > 0) return ts;
    return (q.weekly_used_pct != null || q.used_pct != null || q.extra_remaining || q.plan) ? 1 : 0;
  };

  const localAccounts = await getAllAccounts(db);
  const localDeleted = (await getSetting(db, "deleted_accounts", {})) || {};
  const mergedDeleted = { ...localDeleted };

  for (const [k, ts] of Object.entries(remoteDeleted || {})) {
    const n = Number(ts);
    if (Number.isFinite(n) && n > Number(mergedDeleted[k] || 0)) {
      mergedDeleted[k] = Math.floor(n);
    }
  }

  const deletedTs = (acc) => {
    const aid = acc.id || "";
    const em = (acc.email || "").trim().toLowerCase();
    return Math.max(Number(mergedDeleted[aid] || 0), em ? Number(mergedDeleted[`email:${em}`] || 0) : 0);
  };

  let added = 0;
  let updated = 0;
  let deletedCount = 0;

  const pendingStmts = [];
  const flushBatch = async () => {
    if (!pendingStmts.length) return;
    if (typeof db.batch === "function") {
      await db.batch(pendingStmts.splice(0, pendingStmts.length));
    } else {
      for (const s of pendingStmts.splice(0, pendingStmts.length)) await s.run();
    }
  };

  // 1. 删除被远端新删除的本地记录
  const activeLocal = [];
  for (const a of localAccounts) {
    if (deletedTs(a) > accountUpdatedTs(a)) {
      pendingStmts.push(db.prepare("DELETE FROM accounts WHERE id = ?").bind(a.id));
      deletedCount += 1;
    } else {
      activeLocal.push(a);
    }
  }
  if (pendingStmts.length >= 40) await flushBatch();

  const findMatch = (rAcc) => {
    const rid = rAcc.id;
    const rem = (rAcc.email || "").trim().toLowerCase();
    const rsess = (rAcc.cookies || {}).hatch_sess;
    if (rid) {
      const m = activeLocal.find((a) => a.id === rid);
      if (m) return m;
    }
    if (rem) {
      const m = activeLocal.find((a) => (a.email || "").trim().toLowerCase() === rem);
      if (m) return m;
    }
    if (rsess) {
      const m = activeLocal.find((a) => (a.cookies || {}).hatch_sess === rsess);
      if (m) return m;
    }
    return null;
  };

  const now = Math.floor(Date.now() / 1000);
  for (const raw of remoteAccounts || []) {
    if (!raw || typeof raw !== "object") continue;
    const rAcc = JSON.parse(JSON.stringify(raw));
    const rTs = accountUpdatedTs(rAcc);
    if (deletedTs(rAcc) > rTs) continue;

    const local = findMatch(rAcc);
    if (!local) {
      if (!rAcc.id) rAcc.id = newAccountId();
      if (!includeProxy) {
        delete rAcc.proxy;
        delete rAcc.proxy_status;
      }
      rAcc.cookies = rAcc.cookies || {};
      rAcc.cookies_exp = rAcc.cookies_exp || {};
      rAcc.updated_at = rTs || now;
      await saveAccount(db, rAcc);
      activeLocal.push(rAcc);
      added += 1;
      continue;
    }

    const lTs = accountUpdatedTs(local);
    let changed = false;
    if (rTs > lTs) {
      for (const k of metaKeys) {
        if (k in rAcc) {
          const val = rAcc[k];
          if (["password", "totp_secret", "verify_url", "email", "fingerprint"].includes(k) && !val && local[k]) continue;
          if (JSON.stringify(local[k]) !== JSON.stringify(val)) {
            local[k] = val;
            changed = true;
          }
        }
      }
      local.updated_at = rTs;
    }

    if (quotaTs(rAcc) > quotaTs(local)) {
      local.quota = rAcc.quota;
      changed = true;
    }

    const lFresh = cookieFreshness(local);
    const rFresh = cookieFreshness(rAcc);
    const lOut = Number(local.logged_out_at || 0);
    const rOut = Number(rAcc.logged_out_at || 0);

    if (rOut > lOut && rOut >= lFresh && rOut >= rFresh) {
      local.cookies = {};
      local.cookies_exp = {};
      local.expires_at = null;
      local.expiry_anchor = null;
      local.synced_at = null;
      local.last_keepalive = null;
      local.first_login_at = null;
      local.ok = null;
      local.session_meta = {};
      local.logged_out_at = rOut;
      if (rAcc.note) local.note = rAcc.note;
      changed = true;
    } else if (rFresh > lFresh && rFresh > Math.max(lOut, rOut)) {
      for (const ck of [
        "cookies", "cookies_exp", "expires_at", "expiry_anchor",
        "synced_at", "last_keepalive", "checked_at", "session_meta",
        "ok", "note",
      ]) {
        if (ck in rAcc) local[ck] = rAcc[ck];
      }
      local.logged_out_at = null;
      changed = true;
    }

    if (changed) {
      local.updated_at = Math.max(lTs, rTs);
      await saveAccount(db, local);
      updated += 1;
    }
  }

  await flushBatch();
  const delEntries = Object.entries(mergedDeleted);
  const trimmedDeleted = delEntries.length > 500
    ? Object.fromEntries(delEntries.sort((a, b) => Number(a[1] || 0) - Number(b[1] || 0)).slice(-500))
    : mergedDeleted;
  await setSetting(db, "deleted_accounts", trimmedDeleted);
  return { added, updated, deleted: deletedCount, total: activeLocal.length };
}
