/**
 * Muse 账号卡密智能解析 + Web Crypto RFC 6238 TOTP 算码（Cloudflare Pages Functions）
 */

const EMAIL_RE = /([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})/;
const URL_RE = /(https?:\/\/[^\s<>'"\]】）)]+)/i;
const KV_RE = /^\s*([A-Za-z0-9_\u4e00-\u9fff\s/\-]+?)\s*[:：=]\s*(.+?)\s*$/;
const TUTORIAL_TAIL_RE = /(?:^|----|\n)\s*(?:【?\s*登录必看|第一步\s*[:：]|教程\s*[:：]|使用说明\s*[:：]|登录说明\s*[:：])[\s\S]*$/i;
const TUTORIAL_KEYWORDS = ["教程", "第一步", "第二步", "第三步", "必看", "无痕", "梯子", "节点", "muse.ai", "自拍", "人脸"];

export const LOGIN_TYPE_LABELS = {
  email_otp: "邮箱+接码链接",
  password_2fa: "密码+2FA",
  password_otp: "密码+接码链接",
  password: "邮箱+密码",
  cookie: "Cookie",
};

export function loginTypeLabel(lt) {
  return LOGIN_TYPE_LABELS[lt || ""] || "待登录";
}

const B32_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567";

export function normalizeTotpSecret(raw) {
  if (!raw) return "";
  const cleaned = String(raw).replace(/[\s\-_]+/g, "").toUpperCase().replace(/=+$/, "");
  if (cleaned.length < 12 || !/^[A-Z2-7]+$/.test(cleaned)) return "";
  const bytes = base32Decode(cleaned);
  return bytes && bytes.length >= 8 ? cleaned : "";
}

function base32Decode(str) {
  let bits = 0;
  let value = 0;
  const out = [];
  for (let i = 0; i < str.length; i++) {
    const idx = B32_ALPHABET.indexOf(str[i]);
    if (idx === -1) return null;
    value = (value << 5) | idx;
    bits += 5;
    if (bits >= 8) {
      out.push((value >>> (bits - 8)) & 0xff);
      bits -= 8;
    }
  }
  return new Uint8Array(out);
}

export async function generateTotp(secret, forTime = null, period = 30, digits = 6) {
  const norm = normalizeTotpSecret(secret);
  if (!norm) return null;
  const keyBytes = base32Decode(norm);
  if (!keyBytes) return null;

  const now = forTime === null ? Date.now() / 1000 : Number(forTime);
  const counter = Math.floor(now / period);
  const remaining = Math.max(1, period - Math.floor(now % period));

  const msg = new Uint8Array(8);
  let c = BigInt(counter);
  for (let i = 7; i >= 0; i--) {
    msg[i] = Number(c & 0xffn);
    c >>= 8n;
  }

  const cryptoKey = await crypto.subtle.importKey(
    "raw",
    keyBytes,
    { name: "HMAC", hash: "SHA-1" },
    false,
    ["sign"],
  );
  const sig = new Uint8Array(await crypto.subtle.sign("HMAC", cryptoKey, msg));
  const offset = sig[sig.length - 1] & 0x0f;
  const bin =
    ((sig[offset] & 0x7f) << 24) |
    ((sig[offset + 1] & 0xff) << 16) |
    ((sig[offset + 2] & 0xff) << 8) |
    (sig[offset + 3] & 0xff);
  const code = String(bin % (10 ** digits)).padStart(digits, "0");
  return { code, remaining, period };
}

function isMuseSiteUrl(url) {
  try {
    const host = new URL(url).hostname.toLowerCase();
    return host === "muse.ai" || host.endsWith(".muse.ai");
  } catch {
    return false;
  }
}

function isTotpSiteUrl(url) {
  try {
    const host = new URL(url).hostname.toLowerCase();
    return host.includes("2fa.live") || host.startsWith("2fa.");
  } catch {
    return false;
  }
}

function extractHints(rawText) {
  let region = "";
  if (/日本\s*[（(]?\s*JP|JP\s*[）)]?\s*节点|切到.{0,6}日本|固定日本节点/i.test(rawText)) region = "JP";
  else if (/美国\s*[（(]?\s*US|US\s*[）)]?\s*节点|固定美国节点/i.test(rawText)) region = "US";
  else if (/新加坡\s*[（(]?\s*SG|SG\s*[）)]?\s*节点/i.test(rawText)) region = "SG";
  else if (/香港\s*[（(]?\s*HK|HK\s*[）)]?\s*节点/i.test(rawText)) region = "HK";

  const notes = [];
  if (/Enter password instead|改为使用密码|使用密码登录/i.test(rawText)) notes.push("选「使用密码登录」");
  if (/人脸|自拍|Record a video selfie/i.test(rawText)) notes.push("遇自拍验证按提示提交");
  if (/Add card|绑卡/i.test(rawText)) notes.push("切勿绑卡");
  return [region, notes.join("；")];
}

function preprocessCardsText(rawText) {
  const out = [];
  let strippedChars = 0;
  let i = 0;
  const n = rawText.length;

  while (i < n) {
    if (rawText[i] === "【") {
      let depth = 1;
      let j = i + 1;
      while (j < n && depth > 0) {
        if (rawText[j] === "【") depth += 1;
        else if (rawText[j] === "】") depth -= 1;
        j += 1;
      }
      const block = rawText.slice(i, j);
      const low = block.toLowerCase();
      if (TUTORIAL_KEYWORDS.some((k) => low.includes(k))) {
        strippedChars += block.length;
        const [region, notes] = extractHints(block);
        if (region || notes) out.push(`\n__CARD_HINT__:${region}|${notes}\n`);
        else out.push("\n");
        i = j;
        continue;
      }
    }
    out.push(rawText[i]);
    i += 1;
  }

  let text = out.join("");
  text = text.replace(/([^\s])((?:账号|邮箱)\s*[:：])/g, "$1\n$2");
  return [text, strippedChars];
}

function splitIntoCardBlocks(rawText) {
  const text = (rawText || "").trim();
  if (!text) return [];
  const blocks = [];
  let curLines = [];
  let curHasEmail = false;

  const flush = () => {
    if (curLines.length) {
      const joined = curLines.join("\n").trim();
      if (joined) blocks.push(joined);
      curLines = [];
      curHasEmail = false;
    }
  };

  for (const rawLine of text.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line || line.startsWith("#")) {
      flush();
      continue;
    }
    if (line.startsWith("__CARD_HINT__:")) {
      if (curLines.length) {
        curLines.push(line);
        flush();
      } else if (blocks.length) {
        blocks[blocks.length - 1] += "\n" + line;
      }
      continue;
    }

    const hasSep = line.includes("----") || line.includes("|") || line.includes("\t");
    const lineEmail = EMAIL_RE.test(line);
    if (hasSep && lineEmail) {
      flush();
      curLines = [line];
      curHasEmail = true;
      continue;
    }

    const isAnchor =
      lineEmail &&
      (/^\s*(?:账号|邮箱|email|mail|user|username)\s*[:：=]/i.test(line) ||
        new RegExp(`^${EMAIL_RE.source}$`).test(line));
    if (isAnchor && curHasEmail) flush();

    curLines.push(line);
    if (lineEmail) curHasEmail = true;
  }
  flush();
  return blocks;
}

function classifyKey(rawKey) {
  const k = rawKey.replace(/[\s_\-]+/g, "").toLowerCase();
  if (["2fa取码", "2fa网址", "取码网址", "totpurl", "2faurl", "2falink"].some((x) => k.includes(x))) return "totp_url";
  if (["2fa", "totp", "谷歌验证", "二步验证", "动态密钥", "密钥", "secret"].some((x) => k.includes(x))) return "totp_secret";
  if (["接码", "收码", "收验证码", "验证码链接", "收件箱", "verifyurl", "otpurl", "mailurl", "codelink", "inbox"].some((x) => k.includes(x))) return "verify_url";
  if (["密码", "password", "passwd", "pass", "pwd"].some((x) => k.includes(x))) return "password";
  if (["账号", "邮箱", "email", "mail", "user", "account"].some((x) => k.includes(x))) return "email";
  if (["代理", "proxy"].some((x) => k.includes(x))) return "proxy";
  if (["地区", "节点", "region", "country"].some((x) => k.includes(x))) return "region";
  if (["标签", "名称", "label", "name"].some((x) => k.includes(x))) return "label";
  if (["备注", "说明", "remark", "note"].some((x) => k.includes(x))) return "remark";
  if (["link", "url", "网址", "链接"].includes(k)) return "url_generic";
  return "";
}

function parseSingleCardText(rawBlock) {
  let regionHint = "";
  const tutorialNotesList = [];
  const bodyLines = [];
  for (const ln of rawBlock.split(/\r?\n/)) {
    if (ln.startsWith("__CARD_HINT__:")) {
      const payload = ln.slice("__CARD_HINT__:".length);
      const idx = payload.indexOf("|");
      const r = idx >= 0 ? payload.slice(0, idx) : "";
      const nt = idx >= 0 ? payload.slice(idx + 1) : payload;
      if (r && !regionHint) regionHint = r;
      if (nt) tutorialNotesList.push(nt);
    } else {
      bodyLines.push(ln);
    }
  }
  const bodyText = bodyLines.join("\n");
  if (!regionHint && !tutorialNotesList.length) {
    const [r, tn] = extractHints(bodyText);
    regionHint = r;
    if (tn) tutorialNotesList.push(tn);
  }
  const tutorialNotes = tutorialNotesList.join("；");
  const cleaned = bodyText.replace(TUTORIAL_TAIL_RE, "").replace(/(?:----|\|)+\s*$/, "").trim();
  const strippedChars = Math.max(0, bodyText.length - cleaned.length);
  if (!cleaned) return [null, strippedChars];

  const segments = [];
  for (const line of cleaned.split(/\r?\n/)) {
    const s = line.trim();
    if (!s) continue;
    let parts = [s];
    if (s.includes("----")) parts = s.split("----");
    else if (s.includes("\t")) parts = s.split("\t");
    else if (s.includes("|")) parts = s.split("|");
    for (const p of parts) {
      if (p.trim()) segments.push(p.trim());
    }
  }

  let email = "";
  let password = "";
  let totpSecret = "";
  let totpUrl = "";
  let verifyUrl = "";
  let label = "";
  let remark = "";
  let proxyUrl = "";
  const extraNotes = [];

  for (const seg of segments) {
    const kv = KV_RE.exec(seg);
    if (kv && !/^https?$/i.test(kv[1])) {
      const field = classifyKey(kv[1]);
      const val = kv[2].trim();
      if (field === "email") {
        const m = EMAIL_RE.exec(val);
        email = (m ? m[1] : val).trim().toLowerCase();
        continue;
      }
      if (field === "password") { password = val; continue; }
      if (field === "totp_secret") { totpSecret = normalizeTotpSecret(val) || val; continue; }
      if (field === "totp_url") {
        const m = URL_RE.exec(val);
        totpUrl = m ? m[1] : val;
        continue;
      }
      if (field === "verify_url") {
        const m = URL_RE.exec(val);
        const cand = m ? m[1] : val;
        if (cand && !isMuseSiteUrl(cand)) verifyUrl = cand;
        continue;
      }
      if (field === "proxy") { proxyUrl = val; continue; }
      if (field === "region") { regionHint = val.toUpperCase().slice(0, 16); continue; }
      if (field === "label") { label = val; continue; }
      if (field === "remark") { remark = val; continue; }
      if (field === "url_generic") {
        const m = URL_RE.exec(val);
        const cand = m ? m[1] : val;
        if (isTotpSiteUrl(cand)) totpUrl = totpUrl || cand;
        else if (!isMuseSiteUrl(cand)) verifyUrl = verifyUrl || cand;
        continue;
      }
    }

    if (/^https?:\/\//i.test(seg)) {
      const m = URL_RE.exec(seg);
      if (m) {
        const cand = m[1];
        if (isMuseSiteUrl(cand)) continue;
        if (isTotpSiteUrl(cand)) totpUrl = totpUrl || cand;
        else if (!verifyUrl) verifyUrl = cand;
        continue;
      }
    }

    const emailM = EMAIL_RE.exec(seg);
    if (emailM && !email) {
      email = emailM[1].trim().toLowerCase();
      const rest = (seg.slice(0, emailM.index) + seg.slice(emailM.index + emailM[0].length)).replace(/^[\s:\-|]+|[\s:\-|]+$/g, "");
      if (rest && !label && rest.length <= 32 && !rest.toLowerCase().includes("http")) label = rest;
      continue;
    }

    if (/^socks5h?:\/\//i.test(seg)) {
      proxyUrl = proxyUrl || seg;
      continue;
    }

    const normTotp = normalizeTotpSecret(seg);
    if (normTotp && !totpSecret && (password || (normTotp.length >= 16 && seg === seg.toUpperCase()))) {
      totpSecret = normTotp;
      continue;
    }

    if (email && !password && seg.length <= 128 && !seg.includes(" ")) {
      password = seg;
      continue;
    }

    if (seg && seg.length <= 120) extraNotes.push(seg);
  }

  if (!email && !verifyUrl && !password) return [null, strippedChars];

  let loginType = "email_otp";
  if (totpSecret) loginType = "password_2fa";
  else if (password && verifyUrl) loginType = "password_otp";
  else if (password) loginType = "password";

  const mergedNotes = [tutorialNotes, ...extraNotes].filter(Boolean).join("；").slice(0, 200);
  return [{
    email,
    label: label || email || "未命名账号",
    login_type: loginType,
    login_type_label: loginTypeLabel(loginType),
    password,
    totp_secret: totpSecret,
    totp_valid: Boolean(normalizeTotpSecret(totpSecret)),
    totp_url: totpUrl,
    verify_url: verifyUrl,
    region_hint: regionHint,
    login_notes: mergedNotes,
    remark,
    proxy_url: proxyUrl,
  }, strippedChars];
}

export function parseAccountCards(rawText) {
  const text = (rawText || "").trim();
  if (!text) return { entries: [], skipped: [], noise_stripped_chars: 0, format_hint: "空内容" };

  const entries = [];
  const skipped = [];
  let totalStripped = 0;
  const seenEmails = new Set();

  if (text[0] === "[" || text[0] === "{") {
    try {
      const data = JSON.parse(text);
      let items = null;
      if (Array.isArray(data)) items = data;
      else if (data && typeof data === "object") {
        if (Array.isArray(data.accounts)) items = data.accounts;
        else if (["email", "verify_url", "password", "totp_secret"].some((k) => k in data)) items = [data];
      }
      if (items) {
        for (const it of items) {
          if (!it || typeof it !== "object") continue;
          const email = String(it.email || "").trim().toLowerCase();
          const password = String(it.password || "");
          const totpRaw = String(it.totp_secret || "");
          const totpSecret = normalizeTotpSecret(totpRaw) || totpRaw.trim();
          const verifyUrl = String(it.verify_url || "").trim();
          const totpUrl = String(it.totp_url || "").trim();
          if (!(email || verifyUrl || password)) continue;
          if (email && seenEmails.has(email)) {
            skipped.push({ email, reason: "粘贴内容内邮箱重复" });
            continue;
          }
          if (email) seenEmails.add(email);
          let lt = String(it.login_type || "").trim();
          if (!lt) {
            if (totpSecret) lt = "password_2fa";
            else if (password && verifyUrl) lt = "password_otp";
            else if (password) lt = "password";
            else lt = "email_otp";
          }
          entries.push({
            email,
            label: String(it.label || email || "未命名账号").trim(),
            login_type: lt,
            login_type_label: loginTypeLabel(lt),
            password,
            totp_secret: totpSecret,
            totp_valid: Boolean(normalizeTotpSecret(totpSecret)),
            totp_url: totpUrl,
            verify_url: verifyUrl,
            region_hint: String(it.region_hint || "").trim().toUpperCase(),
            login_notes: String(it.login_notes || "").trim().slice(0, 200),
            remark: String(it.remark || "").trim(),
            proxy_url: String(it.proxy_url || "").trim(),
          });
        }
        return { entries, skipped, noise_stripped_chars: 0, format_hint: "JSON 账号列表" };
      }
    } catch {
      /* 非 JSON，走文本解析 */
    }
  }

  const [preprocessed, preStripped] = preprocessCardsText(text);
  totalStripped += preStripped;
  const blocks = splitIntoCardBlocks(preprocessed);

  blocks.forEach((blk, idx) => {
    const [card, st] = parseSingleCardText(blk);
    totalStripped += st;
    if (!card) {
      skipped.push({ line: idx + 1, raw: blk.slice(0, 40), reason: "未识别出邮箱、密码或接码链接" });
      return;
    }
    if (card.email && seenEmails.has(card.email)) {
      skipped.push({ email: card.email, label: card.label, reason: "粘贴内容内邮箱重复" });
      return;
    }
    if (card.email) seenEmails.add(card.email);
    entries.push(card);
  });

  let formatHint = "智能卡密文本";
  if (entries.length) {
    const types = Array.from(new Set(entries.map((e) => e.login_type_label))).sort();
    formatHint = types.join(" / ");
    if (totalStripped > 0) formatHint += `（已自动剥离 ${totalStripped} 字教程噪音）`;
  }
  return { entries, skipped, noise_stripped_chars: totalStripped, format_hint: formatHint };
}

export function extractOtpCodes(text) {
  if (!text) return [];
  const plain = String(text)
    .replace(/<script[^>]*>[\s\S]*?<\/script>/gi, " ")
    .replace(/<style[^>]*>[\s\S]*?<\/style>/gi, " ")
    .replace(/<[^>]+>/g, " ")
    .replace(/\s+/g, " ")
    .trim();

  const ranked = [];
  const kwRe = /(?:验证码|code|otp|verification|muse|登录|安全码|token)[^0-9]{0,24}(\d{6})\b/gi;
  let m;
  while ((m = kwRe.exec(plain)) !== null) {
    if (!ranked.includes(m[1])) ranked.push(m[1]);
  }
  const genRe = /(?<![0-9A-Za-z])(\d{6})(?![0-9A-Za-z])/g;
  while ((m = genRe.exec(plain)) !== null) {
    if (!ranked.includes(m[1])) ranked.push(m[1]);
  }
  return ranked.slice(0, 6);
}
