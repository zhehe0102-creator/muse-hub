"""Muse 账号卡密智能解析与本地 RFC 6238 TOTP 算码。"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import struct
import time
from urllib.parse import urlparse

_EMAIL_RE = re.compile(r"([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})")
_URL_RE = re.compile(r"(https?://[^\s<>'\"\]】）)]+)", re.I)

_TUTORIAL_BLOCK_RE = re.compile(
    r"【[^】]*(?:教程|第一步|第二步|第三步|必看|无痕|梯子|节点|muse\.ai|自拍|人脸)[^】]*】?",
    re.I | re.S,
)
_TUTORIAL_TAIL_RE = re.compile(
    r"(?:^|----|\n)\s*(?:【?\s*登录必看|第一步\s*[:：]|教程\s*[:：]|使用说明\s*[:：]|登录说明\s*[:：]).*$",
    re.I | re.S,
)

_KV_RE = re.compile(r"^\s*([A-Za-z0-9_\u4e00-\u9fff\s/\-]+?)\s*[:：=]\s*(.+?)\s*$")

_LOGIN_TYPE_LABELS = {
    "email_otp": "邮箱+接码链接",
    "password_2fa": "密码+2FA",
    "password_otp": "密码+接码链接",
    "password": "邮箱+密码",
    "cookie": "Cookie",
}


def login_type_label(login_type: str | None) -> str:
    return _LOGIN_TYPE_LABELS.get(login_type or "", "待登录")


def normalize_totp_secret(raw: str | None) -> str:
    """规范化并校验 Base32 TOTP 密钥，无效则返回空串。"""
    if not raw:
        return ""
    cleaned = re.sub(r"[\s\-_]+", "", str(raw)).upper().rstrip("=")
    if len(cleaned) < 12 or not re.fullmatch(r"[A-Z2-7]+", cleaned):
        return ""
    pad_len = (-len(cleaned)) % 8
    try:
        decoded = base64.b32decode(cleaned + ("=" * pad_len), casefold=True)
    except Exception:  # noqa: BLE001
        return ""
    if len(decoded) < 8:
        return ""
    return cleaned


def generate_totp(secret: str | None, for_time: float | None = None,
                  period: int = 30, digits: int = 6) -> dict | None:
    """基于 RFC 6238 计算 6 位 TOTP 验证码与当前窗口剩余秒数。"""
    norm = normalize_totp_secret(secret)
    if not norm:
        return None
    pad_len = (-len(norm)) % 8
    key = base64.b32decode(norm + ("=" * pad_len), casefold=True)
    now = time.time() if for_time is None else float(for_time)
    counter = int(now // period)
    remaining = max(1, period - int(now % period))
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    code = str(code_int % (10 ** digits)).zfill(digits)
    return {"code": code, "remaining": remaining, "period": period}


def _is_muse_site_url(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:  # noqa: BLE001
        return False
    return host == "muse.ai" or host.endswith(".muse.ai")


def _is_totp_site_url(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:  # noqa: BLE001
        return False
    return "2fa.live" in host or host.startswith("2fa.")


_TUTORIAL_KEYWORDS = ("教程", "第一步", "第二步", "第三步", "必看", "无痕", "梯子", "节点", "muse.ai", "自拍", "人脸")


def _extract_hints(raw_text: str) -> tuple[str, str]:
    """从原始卡密/教程文本中提取精简的地区节点与登录要点。"""
    region = ""
    if re.search(r"日本\s*[（(]?\s*JP|JP\s*[）)]?\s*节点|切到.{0,6}日本|固定日本节点", raw_text, re.I):
        region = "JP"
    elif re.search(r"美国\s*[（(]?\s*US|US\s*[）)]?\s*节点|固定美国节点", raw_text, re.I):
        region = "US"
    elif re.search(r"新加坡\s*[（(]?\s*SG|SG\s*[）)]?\s*节点", raw_text, re.I):
        region = "SG"
    elif re.search(r"香港\s*[（(]?\s*HK|HK\s*[）)]?\s*节点", raw_text, re.I):
        region = "HK"

    notes: list[str] = []
    if re.search(r"Enter password instead|改为使用密码|使用密码登录", raw_text, re.I):
        notes.append("选「使用密码登录」")
    if re.search(r"人脸|自拍|Record a video selfie", raw_text, re.I):
        notes.append("遇自拍验证按提示提交")
    if re.search(r"Add card|绑卡", raw_text, re.I):
        notes.append("切勿绑卡")
    return region, "；".join(notes)


def _preprocess_cards_text(raw_text: str) -> tuple[str, int]:
    """按成对【...】剥离嵌套教程块，同时切分粘连在一起的多张卡密。"""
    out: list[str] = []
    stripped_chars = 0
    i = 0
    n = len(raw_text)

    while i < n:
        if raw_text[i] == "【":
            depth = 1
            j = i + 1
            while j < n and depth > 0:
                if raw_text[j] == "【":
                    depth += 1
                elif raw_text[j] == "】":
                    depth -= 1
                j += 1
            block = raw_text[i:j]
            low = block.lower()
            if any(k in low for k in _TUTORIAL_KEYWORDS):
                stripped_chars += len(block)
                region, notes = _extract_hints(block)
                if region or notes:
                    out.append(f"\n__CARD_HINT__:{region}|{notes}\n")
                else:
                    out.append("\n")
                i = j
                continue
        out.append(raw_text[i])
        i += 1

    text = "".join(out)
    # 兼容无换行直接粘连的多条 `账号：...` / `邮箱：...`
    text = re.sub(r"(?<=[^\s])(?=(?:账号|邮箱)\s*[:：])", "\n", text)
    return text, stripped_chars


def _strip_tutorial_noise(raw_text: str) -> tuple[str, int]:
    """移除单块内残留的教程尾注，返回清洗后文本和移除字符数。"""
    cleaned = _TUTORIAL_TAIL_RE.sub("", raw_text)
    cleaned = re.sub(r"(?:----|\|)+\s*$", "", cleaned.strip())
    removed = max(0, len(raw_text) - len(cleaned))
    return cleaned.strip(), removed


def _split_into_card_blocks(raw_text: str) -> list[str]:
    """将混合粘贴文本切分为单张卡密块（支持单行粘连、单行一条、多行块）。"""
    text = (raw_text or "").strip()
    if not text:
        return []

    blocks: list[str] = []
    cur_lines: list[str] = []
    cur_has_email = False

    def flush():
        nonlocal cur_lines, cur_has_email
        if cur_lines:
            joined = "\n".join(cur_lines).strip()
            if joined:
                blocks.append(joined)
            cur_lines = []
            cur_has_email = False

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            flush()
            continue

        if line.startswith("__CARD_HINT__:"):
            if cur_lines:
                cur_lines.append(line)
                flush()
            elif blocks:
                blocks[-1] = blocks[-1] + "\n" + line
            continue

        has_sep = ("----" in line) or ("|" in line) or ("\t" in line)
        line_email = bool(_EMAIL_RE.search(line))
        if has_sep and line_email:
            flush()
            cur_lines = [line]
            cur_has_email = True
            continue

        is_email_anchor = bool(
            line_email and (
                re.match(r"^\s*(?:账号|邮箱|email|mail|user|username)\s*[:：=]", line, re.I)
                or _EMAIL_RE.fullmatch(line)
            )
        )
        if is_email_anchor and cur_has_email:
            flush()

        cur_lines.append(line)
        if line_email:
            cur_has_email = True

    flush()
    return blocks


def _classify_key(raw_key: str) -> str:
    k = re.sub(r"[\s_\-]+", "", raw_key).lower()
    if any(x in k for x in ("2fa取码", "2fa网址", "取码网址", "totpurl", "2faurl", "2falink")):
        return "totp_url"
    if any(x in k for x in ("2fa", "totp", "谷歌验证", "二步验证", "动态密钥", "密钥", "secret")):
        return "totp_secret"
    if any(x in k for x in ("接码", "收码", "收验证码", "验证码链接", "收件箱", "verifyurl", "otpurl", "mailurl", "codelink", "inbox")):
        return "verify_url"
    if any(x in k for x in ("密码", "password", "passwd", "pass", "pwd")):
        return "password"
    if any(x in k for x in ("账号", "邮箱", "email", "mail", "user", "account")):
        return "email"
    if any(x in k for x in ("代理", "proxy")):
        return "proxy"
    if any(x in k for x in ("地区", "节点", "region", "country")):
        return "region"
    if any(x in k for x in ("标签", "名称", "label", "name")):
        return "label"
    if any(x in k for x in ("备注", "说明", "remark", "note")):
        return "remark"
    if k in ("link", "url", "网址", "链接"):
        return "url_generic"
    return ""


def _parse_single_card_text(raw_block: str) -> tuple[dict | None, int]:
    """解析单张卡密文本，返回 (结构化字典或None, 剥离噪音字符数)。"""
    region_hint = ""
    tutorial_notes_list: list[str] = []
    body_lines: list[str] = []
    for ln in raw_block.splitlines():
        if ln.startswith("__CARD_HINT__:"):
            payload = ln[len("__CARD_HINT__:"):]
            r, nt = payload.split("|", 1) if "|" in payload else ("", payload)
            if r and not region_hint:
                region_hint = r
            if nt:
                tutorial_notes_list.append(nt)
        else:
            body_lines.append(ln)
    body_text = "\n".join(body_lines)
    if not region_hint and not tutorial_notes_list:
        region_hint, tn = _extract_hints(body_text)
        if tn:
            tutorial_notes_list.append(tn)
    tutorial_notes = "；".join(tutorial_notes_list)
    cleaned, stripped_chars = _strip_tutorial_noise(body_text)
    if not cleaned:
        return None, stripped_chars

    segments: list[str] = []
    for line in cleaned.splitlines():
        line = line.strip()
        if not line:
            continue
        if "----" in line:
            parts = line.split("----")
        elif "\t" in line:
            parts = line.split("\t")
        elif "|" in line:
            parts = line.split("|")
        else:
            parts = [line]
        for p in parts:
            p = p.strip()
            if p:
                segments.append(p)

    email = ""
    password = ""
    totp_secret = ""
    totp_url = ""
    verify_url = ""
    label = ""
    remark = ""
    proxy_url = ""
    extra_notes: list[str] = []

    for seg in segments:
        kv = _KV_RE.match(seg)
        if kv:
            raw_k, raw_v = kv.group(1), kv.group(2).strip()
            # 防止把 https://... 中的冒号误切分为键值对
            if not re.match(r"^https?$", raw_k, re.I):
                field = _classify_key(raw_k)
                if field == "email":
                    m = _EMAIL_RE.search(raw_v)
                    email = (m.group(1) if m else raw_v).strip().lower()
                    continue
                if field == "password":
                    password = raw_v
                    continue
                if field == "totp_secret":
                    norm = normalize_totp_secret(raw_v)
                    totp_secret = norm or raw_v.strip()
                    continue
                if field == "totp_url":
                    m = _URL_RE.search(raw_v)
                    totp_url = m.group(1) if m else raw_v
                    continue
                if field == "verify_url":
                    m = _URL_RE.search(raw_v)
                    cand = m.group(1) if m else raw_v
                    if cand and not _is_muse_site_url(cand):
                        verify_url = cand
                    continue
                if field == "proxy":
                    proxy_url = raw_v
                    continue
                if field == "region":
                    region_hint = raw_v.upper()[:16]
                    continue
                if field == "label":
                    label = raw_v
                    continue
                if field == "remark":
                    remark = raw_v
                    continue
                if field == "url_generic":
                    m = _URL_RE.search(raw_v)
                    cand = m.group(1) if m else raw_v
                    if _is_totp_site_url(cand):
                        totp_url = totp_url or cand
                    elif not _is_muse_site_url(cand):
                        verify_url = verify_url or cand
                    continue

        # 无标签位置推断
        url_m = _URL_RE.search(seg)
        if url_m and seg.strip().lower().startswith(("http://", "https://")):
            cand = url_m.group(1)
            if _is_muse_site_url(cand):
                continue
            if _is_totp_site_url(cand):
                totp_url = totp_url or cand
            elif not verify_url:
                verify_url = cand
            continue

        email_m = _EMAIL_RE.search(seg)
        if email_m and not email:
            email = email_m.group(1).strip().lower()
            rest = (seg[:email_m.start()] + seg[email_m.end():]).strip(" :-|")
            if rest and not label and len(rest) <= 32 and "http" not in rest.lower():
                # 前置短标签，例如 "小号1 foo@bar.com"
                label = rest
            continue

        if seg.lower().startswith(("socks5://", "socks5h://", "http://", "https://")) and not verify_url:
            if any(seg.lower().startswith(p) for p in ("socks5://", "socks5h://")):
                proxy_url = proxy_url or seg
                continue

        norm_totp = normalize_totp_secret(seg)
        if norm_totp and not totp_secret and (password or len(norm_totp) >= 16 and seg.isupper()):
            totp_secret = norm_totp
            continue

        if email and not password and len(seg) <= 128 and " " not in seg:
            password = seg
            continue

        if seg and len(seg) <= 120:
            extra_notes.append(seg)

    if not email and not verify_url and not password:
        return None, stripped_chars

    if totp_secret:
        login_type = "password_2fa"
    elif password and verify_url:
        login_type = "password_otp"
    elif password:
        login_type = "password"
    else:
        login_type = "email_otp"

    merged_notes = "；".join(x for x in [tutorial_notes, *extra_notes] if x)[:200]
    card = {
        "email": email,
        "label": label or email or "未命名账号",
        "login_type": login_type,
        "login_type_label": login_type_label(login_type),
        "password": password,
        "totp_secret": totp_secret,
        "totp_valid": bool(normalize_totp_secret(totp_secret)),
        "totp_url": totp_url,
        "verify_url": verify_url,
        "region_hint": region_hint,
        "login_notes": merged_notes,
        "remark": remark,
        "proxy_url": proxy_url,
    }
    return card, stripped_chars


def parse_account_cards(raw_text: str) -> dict:
    """智能解析单条或批量 Muse 账号卡密（支持邮箱+接码链接、邮箱+密码+2FA+长教程等）。"""
    text = (raw_text or "").strip()
    if not text:
        return {"entries": [], "skipped": [], "noise_stripped_chars": 0, "format_hint": "空内容"}

    entries: list[dict] = []
    skipped: list[dict] = []
    total_stripped = 0
    seen_emails: set[str] = set()
    format_hint = "智能卡密文本"

    # 支持 JSON 数组/对象直接导入
    if text[:1] in "[{":
        try:
            data = json.loads(text)
        except Exception:  # noqa: BLE001
            data = None
        items = None
        if isinstance(data, list):
            items = data
        elif isinstance(data, dict):
            if isinstance(data.get("accounts"), list):
                items = data["accounts"]
            elif any(k in data for k in ("email", "verify_url", "password", "totp_secret")):
                items = [data]
        if items is not None:
            format_hint = "JSON 账号列表"
            for it in items:
                if not isinstance(it, dict):
                    continue
                email = str(it.get("email") or "").strip().lower()
                password = str(it.get("password") or "")
                totp_raw = str(it.get("totp_secret") or "")
                totp_secret = normalize_totp_secret(totp_raw) or totp_raw.strip()
                verify_url = str(it.get("verify_url") or "").strip()
                totp_url = str(it.get("totp_url") or "").strip()
                if not (email or verify_url or password):
                    continue
                if email and email in seen_emails:
                    skipped.append({"email": email, "reason": "粘贴内容内邮箱重复"})
                    continue
                if email:
                    seen_emails.add(email)
                ltype = str(it.get("login_type") or "").strip()
                if not ltype:
                    if totp_secret:
                        ltype = "password_2fa"
                    elif password and verify_url:
                        ltype = "password_otp"
                    elif password:
                        ltype = "password"
                    else:
                        ltype = "email_otp"
                entries.append({
                    "email": email,
                    "label": str(it.get("label") or email or "未命名账号").strip(),
                    "login_type": ltype,
                    "login_type_label": login_type_label(ltype),
                    "password": password,
                    "totp_secret": totp_secret,
                    "totp_valid": bool(normalize_totp_secret(totp_secret)),
                    "totp_url": totp_url,
                    "verify_url": verify_url,
                    "region_hint": str(it.get("region_hint") or "").strip().upper(),
                    "login_notes": str(it.get("login_notes") or "").strip()[:200],
                    "remark": str(it.get("remark") or "").strip(),
                    "proxy_url": str(it.get("proxy_url") or "").strip(),
                })
            return {
                "entries": entries,
                "skipped": skipped,
                "noise_stripped_chars": 0,
                "format_hint": format_hint,
            }

    preprocessed, pre_stripped = _preprocess_cards_text(text)
    total_stripped += pre_stripped
    blocks = _split_into_card_blocks(preprocessed)
    for idx, blk in enumerate(blocks, 1):
        card, stripped = _parse_single_card_text(blk)
        total_stripped += stripped
        if not card:
            skipped.append({"line": idx, "raw": blk[:40], "reason": "未识别出邮箱、密码或接码链接"})
            continue
        email = card.get("email") or ""
        if email and email in seen_emails:
            skipped.append({"email": email, "label": card["label"], "reason": "粘贴内容内邮箱重复"})
            continue
        if email:
            seen_emails.add(email)
        entries.append(card)

    if entries:
        types = {e["login_type_label"] for e in entries}
        format_hint = " / ".join(sorted(types))
        if total_stripped > 0:
            format_hint += f"（已自动剥离 {total_stripped} 字教程噪音）"

    return {
        "entries": entries,
        "skipped": skipped,
        "noise_stripped_chars": total_stripped,
        "format_hint": format_hint,
    }


def extract_otp_codes(text: str | None) -> list[str]:
    """从接码 API 返回的 JSON/HTML/邮件正文中精准提取 6 位或 4~8 位数字验证码（优先关键词邻近匹配）。"""
    raw = str(text or "")
    if not raw.strip():
        return []
    plain = re.sub(r"<script[^>]*>.*?</script>", " ", raw, flags=re.I | re.S)
    plain = re.sub(r"<style[^>]*>.*?</style>", " ", plain, flags=re.I | re.S)
    plain = re.sub(r"<[^>]+>", " ", plain)
    plain = re.sub(r"\s+", " ", plain).strip()
    out: list[str] = []
    seen: set[str] = set()

    def _add(code: str):
        if code and code not in seen:
            # 排除常见年份（2020-2035）
            if len(code) == 4 and 2020 <= int(code) <= 2035:
                return
            seen.add(code)
            out.append(code)

    # 1) 关键词邻近提取（优先 6 位，再 4-8 位）
    for pat in (
        r"(?:code|otp|verify|verification|token|pin|muse|验证码|动态码|校验码|登录|安全码)[^\d]{0,24}(\d{6})\b",
        r"(?:code|otp|verify|verification|token|pin|muse|验证码|动态码|校验码|登录|安全码)[^\d]{0,24}(\d{4,8})\b",
    ):
        for m in re.finditer(pat, plain, re.I):
            _add(m.group(1))

    # 2) 兜底独立 6 位数字（按出现顺序）
    for m in re.finditer(r"(?<![0-9A-Za-z])(\d{6})(?![0-9A-Za-z])", plain):
        _add(m.group(1))
    return out[:10]
