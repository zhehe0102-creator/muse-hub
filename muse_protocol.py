"""Muse 原生直连协议栈（Noise_XX_25519_AESGCM_SHA256 + Protobuf）、
纯 HTTP 查额度（Next.js Server Action）与 .meta.com 真实邮箱提取。

设计原则：
1. 所有网络请求均通过 proxy.py 走账号独立代理（支持 {account} 模板与前置二级中转），绝不静默退回直连。
2. 任一原生协议环节不适用（例如未安装 cryptography、分配到 Confidential VM、上游协议变更）时，
   抛出 MuseNativeFallback，调用方无缝回退到现有无头 Chromium CDP 引擎。
3. 严禁在日志或异常消息中打印 Cookie、Token、代理密码等敏感凭据。
"""
from __future__ import annotations

import base64
import datetime as _dt
import hashlib
import hmac
import json
import logging
import os
import re
import socket
import ssl
import threading
import time
import urllib.parse
import uuid
from typing import Any, Iterator

import requests
import websocket

from proxy import connect_via_proxy, request_proxy_context

log = logging.getLogger("muse_protocol")

try:
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    NATIVE_PROTOCOL_AVAILABLE = True
except Exception:  # noqa: BLE001
    NATIVE_PROTOCOL_AVAILABLE = False

MUSE_ORIGIN = "https://muse.ai"
DEFAULT_SUB_ACTION_ID = "40e0249eeae158685b6a8d0c3b203f53dd4f2c7d63"
DEFAULT_NOISE_WS_URL = "wss://hatch.metaaivm.com/v1/noise"
NOISE_PROTOCOL_NAME = b"Noise_XX_25519_AESGCM_SHA256"

SERVICE_DAEMON = 0
SERVICE_SENTINEL = 1
MAX_NOISE_CHUNK = 65489
CREDS_CACHE_TTL = 240.0
SUB_ACTION_CACHE_TTL = 1800.0
DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
)

_ALLOWED_NOISE_HOST_SUFFIXES = (".metaaivm.com", ".muse.ai", ".meta.ai")
_ALLOWED_NOISE_EXACT_HOSTS = ("hatch.metaaivm.com", "muse.ai", "meta.ai")

# 危险审批关键词：自动审批安全阀遇到这些关键词一律拒绝
_DANGEROUS_APPROVAL_RE = re.compile(
    r"\b(delete|remove|rm\s+-rf|drop\s+table|format|wipe|logout|sign\s*out|"
    r"transfer|payment|purchase|checkout|billing|credit\s*card|password|secret|token|"
    r"ssh|sudo|chmod\s+777|shutdown|reboot)\b",
    re.I,
)

# 进程级缓存（带线程锁）
_CACHE_LOCK = threading.Lock()
_SUB_ACTION_CACHE: dict[str, Any] = {"id": DEFAULT_SUB_ACTION_ID, "ts": 0.0}
_CREDS_CACHE: dict[str, tuple[float, dict]] = {}


class MuseProtocolError(RuntimeError):
    """Muse 协议层通用错误。"""


class MuseProtocolAuthError(MuseProtocolError):
    """账号会话已失效（401/403）。"""


class MuseNativeFallback(MuseProtocolError):
    """原生直连不适用或握手失败，需要无缝降级至 CDP 浏览器引擎。"""


# =========================================================================
# 通用 HTTP / Cookie 辅助
# =========================================================================
def build_cookie_header(cookies: dict[str, str] | None) -> str:
    if not isinstance(cookies, dict):
        return ""
    parts = []
    for k, v in cookies.items():
        if not k or v is None:
            continue
        ks = str(k).strip()
        vs = str(v).strip()
        if not ks or any(c in ks for c in ";=\r\n") or any(c in vs for c in "\r\n"):
            continue
        parts.append(f"{ks}={vs}")
    return "; ".join(parts)


def _muse_headers(
    cookie_header: str,
    extra: dict[str, str] | None = None,
    user_agent: str | None = None,
) -> dict[str, str]:
    ua = (user_agent or "").strip() or DEFAULT_UA
    h = {
        "User-Agent": ua,
        "Origin": MUSE_ORIGIN,
        "Referer": f"{MUSE_ORIGIN}/",
        "Accept": "application/json",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Cookie": cookie_header,
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
    }
    if extra:
        h.update(extra)
    return h


def _validate_noise_ws_url(gateway_url: str | None) -> str:
    """校验并规范化 Noise WebSocket 地址，防止 SSRF 指向任意第三方主机。"""
    raw = (gateway_url or "").strip()
    if not raw:
        return DEFAULT_NOISE_WS_URL
    if raw.startswith("https://"):
        raw = "wss://" + raw[len("https://"):]
    elif raw.startswith("http://"):
        raw = "wss://" + raw[len("http://"):]
    elif not raw.startswith("wss://"):
        raw = "wss://" + raw.lstrip("/")
    parsed = urllib.parse.urlsplit(raw)
    host = (parsed.hostname or "").lower()
    if not host or (
        host not in _ALLOWED_NOISE_EXACT_HOSTS
        and not any(host.endswith(suf) for suf in _ALLOWED_NOISE_HOST_SUFFIXES)
    ):
        return DEFAULT_NOISE_WS_URL
    port_part = f":{parsed.port}" if parsed.port else ""
    path = parsed.path or "/v1/noise"
    if not path.endswith("/v1/noise"):
        path = path.rstrip("/") + "/v1/noise"
    return f"wss://{host}{port_part}{path}"


# =========================================================================
# 1. 纯 HTTP 查 Muse 额度（Next.js Server Action: fetchSubscriptionAction）
# =========================================================================
def _discover_sub_action_id(session: requests.Session, cookie_header: str, proxy_opts: dict) -> str | None:
    """从 muse.ai 首页引用的 /_next/static/*.js 中动态发现 fetchSubscriptionAction 的 Next-Action ID。"""
    try:
        r = session.get(
            f"{MUSE_ORIGIN}/",
            headers={
                "User-Agent": DEFAULT_UA,
                "Accept": "text/html,application/xhtml+xml",
                "Cookie": cookie_header,
            },
            timeout=(8, 15),
            **proxy_opts,
        )
        if r.status_code != 200:
            return None
        html = r.text or ""
    except requests.RequestException:
        return None

    scripts = []
    seen = set()
    for m in re.finditer(r'(?:src|href)=["\'](/_next/static/[^"\']+\.js)["\']', html):
        p = m.group(1)
        if p not in seen:
            seen.add(p)
            scripts.append(p)
        if len(scripts) >= 14:
            break

    for path in scripts:
        try:
            jr = session.get(
                f"{MUSE_ORIGIN}{path}",
                headers={"User-Agent": DEFAULT_UA, "Referer": f"{MUSE_ORIGIN}/"},
                timeout=(8, 12),
                **proxy_opts,
            )
            if jr.status_code != 200:
                continue
            body = jr.text or ""
        except requests.RequestException:
            continue
        pos = body.find("fetchSubscriptionAction")
        if pos < 0:
            continue
        window = body[max(0, pos - 240): pos + 120]
        # 匹配 createServerReference("40e024...") 或紧邻的 32~64 位十六进制 Action ID
        m_id = re.search(r'createServerReference\s*\(\s*["\']([0-9a-f]{32,64})["\']', window, re.I)
        if not m_id:
            m_id = re.search(r'["\']([0-9a-f]{40,64})["\']', window, re.I)
        if m_id:
            return m_id.group(1)
    return None


def _extract_subscription_from_rsc(rsc_text: str) -> tuple[dict | None, str | None]:
    """解析 Next.js RSC 文本行，提取 subscription 对象与可能附带的邮箱。"""
    sub_obj = None
    found_email = None

    def _walk(node: Any):
        nonlocal sub_obj, found_email
        if isinstance(node, dict):
            if sub_obj is None and isinstance(node.get("usage"), dict):
                # subscription.usage
                if any(k in node["usage"] for k in ("percentUsed", "percent_used", "quotaStatus", "resetsAt", "resets_at")):
                    sub_obj = node
            if sub_obj is None and isinstance(node.get("subscription"), dict):
                s = node["subscription"]
                if isinstance(s.get("usage"), dict):
                    sub_obj = s
            if found_email is None:
                for ek in ("email", "emailAddress", "email_address"):
                    ev = node.get(ek)
                    if isinstance(ev, str) and "@" in ev and _is_valid_user_email(ev):
                        found_email = ev.strip()
                        break
            for v in node.values():
                if isinstance(v, (dict, list)):
                    _walk(v)
        elif isinstance(node, list):
            for item in node:
                if isinstance(item, (dict, list)):
                    _walk(item)

    for line in (rsc_text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        # RSC 行通常为 "1:{...}" 或 "0:[...]"
        idx_obj = line.find("{")
        idx_arr = line.find("[")
        starts = [i for i in (idx_obj, idx_arr) if i >= 0]
        if not starts:
            continue
        cand = line[min(starts):]
        try:
            parsed = json.loads(cand)
        except Exception:  # noqa: BLE001
            continue
        _walk(parsed)
        if sub_obj is not None and found_email is not None:
            break
    return sub_obj, found_email


def _format_reset_date(resets_at: Any) -> str:
    """将 ISO 时间或时间戳转为 Muse Hub 路由与前端兼容的 'M月D日' 文本。"""
    if not resets_at:
        return ""
    if isinstance(resets_at, (int, float)) and resets_at > 1_000_000_000:
        try:
            dt = _dt.datetime.fromtimestamp(float(resets_at))
            return f"{dt.month}月{dt.day}日"
        except Exception:  # noqa: BLE001
            return str(resets_at)
    s = str(resets_at).strip()
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        return f"{int(m.group(2))}月{int(m.group(3))}日"
    return s


def _map_subscription_to_quota(sub: dict) -> dict:
    """将 Muse Server Action 返回的 subscription 映射为 Muse Hub 现有 quota 数据结构。"""
    usage = sub.get("usage") if isinstance(sub.get("usage"), dict) else {}
    tier = sub.get("tier") if isinstance(sub.get("tier"), dict) else {}

    plan = (
        tier.get("name")
        or sub.get("planName")
        or sub.get("subscriptionType")
        or sub.get("plan")
        or "Free plan"
    )
    state_str = str(usage.get("state") or "").upper()
    q_status = str(usage.get("quotaStatus") or usage.get("quota_status") or "").upper()
    pct_raw = usage.get("percentUsed")
    if pct_raw is None:
        pct_raw = usage.get("percent_used")
    used_pct: float | None = None
    if state_str != "UNLIMITED":
        if pct_raw is not None:
            try:
                v = float(pct_raw)
                if v == v:  # 非 NaN
                    used_pct = max(0.0, min(100.0, round(v, 1)))
            except (TypeError, ValueError):
                used_pct = None
        elif q_status == "DEPLETED":
            used_pct = 100.0

    remaining_pct = round(max(0.0, 100.0 - used_pct), 1) if used_pct is not None else None
    reset_str = _format_reset_date(usage.get("resetsAt") or usage.get("resets_at") or usage.get("resetAt"))
    if not reset_str:
        footer = str(usage.get("usageRowFooter") or usage.get("statusSubtitle") or "")
        if footer:
            reset_str = footer[:60]

    extra_label = str(usage.get("topupRowValueLabel") or "").strip()
    extra_pct: float | None = None
    topup_bal = usage.get("topupBalance")
    topup_tot = usage.get("topupTotal")
    try:
        if topup_bal is not None and topup_tot is not None and float(topup_tot) > 0:
            extra_pct = round(max(0.0, min(100.0, (1.0 - float(topup_bal) / float(topup_tot)) * 100.0)), 1)
            if not extra_label:
                extra_label = f"剩余 {topup_bal}"
    except (TypeError, ValueError):
        pass

    out: dict[str, Any] = {
        "found": True,
        "source": "http_action",
        "plan": str(plan).strip(),
        "checked_at": int(time.time()),
    }
    if used_pct is not None:
        out["weekly_used_pct"] = used_pct
        out["weekly_remaining_pct"] = remaining_pct
    if reset_str:
        out["weekly_reset"] = reset_str
    if extra_label:
        out["extra_left"] = extra_label
        out["extra_remaining"] = extra_label
    if extra_pct is not None:
        out["extra_used_pct"] = extra_pct
    state = usage.get("quotaStatus") or usage.get("state")
    if state:
        out["quota_status"] = str(state)
    raw_parts = [out["plan"]]
    if used_pct is not None:
        raw_parts.append(f"{used_pct}% used")
    if reset_str:
        raw_parts.append(f"resets {reset_str}")
    if extra_label:
        raw_parts.append(extra_label)
    out["raw"] = " | ".join(raw_parts)
    return out


def fetch_muse_quota_http(
    cookies: dict[str, str],
    proxy: dict | None = None,
    timeout: float = 12.0,
    user_agent: str | None = None,
) -> dict | None:
    """纯 HTTP 查 Muse 额度（~200ms，不拉起浏览器、不占 GEN_LOCK）。

    - 成功返回标准 quota dict (`found=True`, `source="http_action"`)；
    - 会话失效（401/403）抛出 MuseProtocolAuthError；
    - 上游结构变更或网络不可达时返回 None（由调用方决定是否回退 CDP）。
    """
    cookie_header = build_cookie_header(cookies)
    if not cookie_header or "hatch_sess" not in (cookies or {}):
        return None

    def _call_action(session: requests.Session, action_id: str, proxy_opts: dict) -> requests.Response:
        headers = _muse_headers(
            cookie_header,
            {
                "Accept": "text/x-component",
                "Content-Type": "text/plain;charset=UTF-8",
                "Next-Action": action_id,
            },
            user_agent=user_agent,
        )
        return session.post(
            f"{MUSE_ORIGIN}/",
            headers=headers,
            data='[{"includeAgreement":true}]',
            timeout=(min(8.0, timeout), timeout),
            allow_redirects=False,
            **proxy_opts,
        )

    with _CACHE_LOCK:
        cached_id = _SUB_ACTION_CACHE.get("id") or DEFAULT_SUB_ACTION_ID

    with request_proxy_context(proxy) as proxy_opts, requests.Session() as session:
        session.trust_env = False
        try:
            resp = _call_action(session, cached_id, proxy_opts)
        except requests.RequestException as exc:
            log.debug("纯 HTTP 查额度网络异常: %s", type(exc).__name__)
            return None

        if resp.status_code in (401, 403):
            raise MuseProtocolAuthError(f"Muse 会话已失效 (HTTP {resp.status_code})")

        sub_obj = None
        if resp.status_code == 200:
            sub_obj, _ = _extract_subscription_from_rsc(resp.text)

        # 若默认/缓存 action_id 未命中，自动从 /_next/static/*.js 发现最新 action_id 并重试一次
        if sub_obj is None:
            now = time.monotonic()
            with _CACHE_LOCK:
                need_discover = (now - float(_SUB_ACTION_CACHE.get("ts") or 0.0)) > 60.0
            if need_discover:
                new_id = _discover_sub_action_id(session, cookie_header, proxy_opts)
                if new_id:
                    with _CACHE_LOCK:
                        _SUB_ACTION_CACHE["id"] = new_id
                        _SUB_ACTION_CACHE["ts"] = now
                    if new_id != cached_id:
                        try:
                            resp2 = _call_action(session, new_id, proxy_opts)
                            if resp2.status_code in (401, 403):
                                raise MuseProtocolAuthError(f"Muse 会话已失效 (HTTP {resp2.status_code})")
                            if resp2.status_code == 200:
                                sub_obj, _ = _extract_subscription_from_rsc(resp2.text)
                        except requests.RequestException:
                            pass

        if sub_obj is None:
            # 再做一次轻量 auth/check，区分“登录失效”与“结构解析未命中”
            try:
                chk = session.post(
                    f"{MUSE_ORIGIN}/api/auth/check",
                    headers=_muse_headers(cookie_header, {"Content-Type": "application/json"}),
                    json={},
                    timeout=(5, 8),
                    allow_redirects=False,
                    **proxy_opts,
                )
                if chk.status_code in (401, 403):
                    raise MuseProtocolAuthError(f"Muse 会话已失效 (HTTP {chk.status_code})")
                if chk.status_code == 200:
                    try:
                        cj = chk.json()
                        if isinstance(cj, dict) and cj.get("ok") is False:
                            raise MuseProtocolAuthError("Muse 会话认证未通过")
                    except ValueError:
                        pass
            except MuseProtocolAuthError:
                raise
            except requests.RequestException:
                pass
            return None

        return _map_subscription_to_quota(sub_obj)


# =========================================================================
# 2. Noise_XX_25519_AESGCM_SHA256 加密协议栈（遵循 Noise Rev 34 标准）
# =========================================================================
def _hmac_sha256(key: bytes, data: bytes) -> bytes:
    return hmac.new(key, data, hashlib.sha256).digest()


def _hkdf_2(chaining_key: bytes, ikm: bytes) -> tuple[bytes, bytes]:
    temp_key = _hmac_sha256(chaining_key, ikm)
    out1 = _hmac_sha256(temp_key, b"\x01")
    out2 = _hmac_sha256(temp_key, out1 + b"\x02")
    return out1, out2


def _aesgcm_nonce(n: int) -> bytes:
    """Noise Protocol Rev 34 Section 4.3: AESGCM 使用 4 字节 0 + 8 字节大端计数器。"""
    if n >= (1 << 64) - 1:
        raise MuseProtocolError("Noise nonce exhausted")
    return b"\x00\x00\x00\x00" + n.to_bytes(8, "big")


class NoiseCipherState:
    def __init__(self, key: bytes | None = None):
        self._key: bytes | None = key
        self._aes: Any = AESGCM(key) if (key is not None and NATIVE_PROTOCOL_AVAILABLE) else None
        self._n: int = 0

    def has_key(self) -> bool:
        return self._aes is not None

    def initialize_key(self, key: bytes):
        self._key = key
        self._aes = AESGCM(key)
        self._n = 0

    def encrypt_with_ad(self, ad: bytes, plaintext: bytes) -> bytes:
        if not self.has_key():
            return plaintext
        ct = self._aes.encrypt(_aesgcm_nonce(self._n), plaintext, ad)
        self._n += 1
        return ct

    def decrypt_with_ad(self, ad: bytes, ciphertext: bytes) -> bytes:
        if not self.has_key():
            return ciphertext
        pt = self._aes.decrypt(_aesgcm_nonce(self._n), ciphertext, ad)
        self._n += 1
        return pt


class NoiseXXInitiator:
    """标准 Noise_XX_25519_AESGCM_SHA256 发起端（客户端）。"""

    def __init__(self, prologue: bytes = b""):
        if not NATIVE_PROTOCOL_AVAILABLE:
            raise MuseNativeFallback("cryptography 未安装，回退至 CDP 浏览器引擎")
        if len(NOISE_PROTOCOL_NAME) <= 32:
            self.h = NOISE_PROTOCOL_NAME.ljust(32, b"\x00")
        else:
            self.h = hashlib.sha256(NOISE_PROTOCOL_NAME).digest()
        self.ck = self.h
        self.cipher = NoiseCipherState()
        self._mix_hash(prologue)
        self._e_priv: X25519PrivateKey | None = None
        self._s_priv: X25519PrivateKey = X25519PrivateKey.generate()
        self._rs_pub: X25519PublicKey | None = None
        self.send_cipher: NoiseCipherState | None = None
        self.recv_cipher: NoiseCipherState | None = None

    def _mix_hash(self, data: bytes):
        self.h = hashlib.sha256(self.h + data).digest()

    def _mix_key(self, ikm: bytes):
        self.ck, temp_k = _hkdf_2(self.ck, ikm)
        self.cipher.initialize_key(temp_k)

    def _encrypt_and_hash(self, plaintext: bytes) -> bytes:
        ct = self.cipher.encrypt_with_ad(self.h, plaintext)
        self._mix_hash(ct)
        return ct

    def _decrypt_and_hash(self, ciphertext: bytes) -> bytes:
        pt = self.cipher.decrypt_with_ad(self.h, ciphertext)
        self._mix_hash(ciphertext)
        return pt

    def write_message_1(self, payload: bytes = b"") -> bytes:
        """-> e"""
        self._e_priv = X25519PrivateKey.generate()
        e_pub = self._e_priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        self._mix_hash(e_pub)
        return e_pub + self._encrypt_and_hash(payload)

    def read_message_2(self, message: bytes) -> bytes:
        """<- e, ee, s, es"""
        if self._e_priv is None or len(message) < 80:
            raise MuseNativeFallback("Noise 握手消息 2 长度非法")
        re_bytes = message[:32]
        self._mix_hash(re_bytes)
        re_pub = X25519PublicKey.from_public_bytes(re_bytes)
        self._mix_key(self._e_priv.exchange(re_pub))

        # 加密后的服务器静态公钥：32 字节 + 16 字节 GCM Tag = 48 字节
        rs_bytes = self._decrypt_and_hash(message[32:80])
        if len(rs_bytes) != 32:
            raise MuseNativeFallback("Noise 服务器静态公钥长度非法")
        self._rs_pub = X25519PublicKey.from_public_bytes(rs_bytes)
        self._mix_key(self._e_priv.exchange(self._rs_pub))

        payload = self._decrypt_and_hash(message[80:])
        return payload

    def write_message_3(self, payload: bytes = b"") -> bytes:
        """-> s, se，随后 Split 进入传输态。"""
        if self._rs_pub is None:
            raise MuseNativeFallback("Noise 握手状态错误")
        s_pub = self._s_priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        out = self._encrypt_and_hash(s_pub)
        self._mix_key(self._s_priv.exchange(self._rs_pub))
        out += self._encrypt_and_hash(payload)
        k1, k2 = _hkdf_2(self.ck, b"")
        self.send_cipher = NoiseCipherState(k1)
        self.recv_cipher = NoiseCipherState(k2)
        return out

    def encrypt_transport(self, plaintext: bytes) -> bytes:
        if self.send_cipher is None:
            raise MuseProtocolError("Noise 尚未完成握手")
        return self.send_cipher.encrypt_with_ad(b"", plaintext)

    def decrypt_transport(self, ciphertext: bytes) -> bytes:
        if self.recv_cipher is None:
            raise MuseProtocolError("Noise 尚未完成握手")
        return self.recv_cipher.decrypt_with_ad(b"", ciphertext)


# =========================================================================
# 3. 轻量 Protobuf 编解码器（完全对齐 Hatch / Muse Wire Format）
# =========================================================================
class PbWriter:
    def __init__(self):
        self._buf = bytearray()

    def _varint(self, v: int):
        v = int(v)
        if v < 0:
            v &= (1 << 64) - 1
        while v >= 0x80:
            self._buf.append((v & 0x7F) | 0x80)
            v >>= 7
        self._buf.append(v)

    def uint64(self, field: int, val: int):
        """显式写入 varint 字段（与 Muse Rust 客户端 PbWriter::uint 保持字节级一致）。"""
        self._varint((field << 3) | 0)
        self._varint(val)

    def bool(self, field: int, val: bool):
        self.uint64(field, 1 if val else 0)

    def bytes_field(self, field: int, data: bytes):
        if not data:
            return
        self._varint((field << 3) | 2)
        self._varint(len(data))
        self._buf.extend(data)

    def string(self, field: int, text: str):
        if not text:
            return
        self.bytes_field(field, text.encode("utf-8"))

    def finish(self) -> bytes:
        return bytes(self._buf)


def pb_decode(data: bytes) -> list[tuple[int, int, Any]]:
    """解码 Protobuf 字节流为 [(field_no, wire_type, value), ...]。"""
    out: list[tuple[int, int, Any]] = []
    pos = 0
    n = len(data)

    def _read_varint() -> int:
        nonlocal pos
        res = 0
        shift = 0
        while pos < n:
            b = data[pos]
            pos += 1
            res |= (b & 0x7F) << shift
            if not (b & 0x80):
                return res
            shift += 7
            if shift > 70:
                raise MuseProtocolError("Protobuf varint overflow")
        raise MuseProtocolError("Protobuf truncated varint")

    while pos < n:
        tag = _read_varint()
        field = tag >> 3
        wt = tag & 7
        if wt == 0:
            out.append((field, wt, _read_varint()))
        elif wt == 1:
            if pos + 8 > n:
                break
            out.append((field, wt, data[pos:pos + 8]))
            pos += 8
        elif wt == 2:
            ln = _read_varint()
            if pos + ln > n:
                break
            out.append((field, wt, data[pos:pos + ln]))
            pos += ln
        elif wt == 5:
            if pos + 4 > n:
                break
            out.append((field, wt, data[pos:pos + 4]))
            pos += 4
        else:
            break
    return out


def _encode_app_request(verb: str, path: str, body: bytes = b"", extra_headers: list[tuple[str, str]] | None = None) -> bytes:
    w = PbWriter()
    w.string(1, verb)
    w.string(2, path)
    headers = [("Accept-Encoding", "identity")]
    if verb.upper() != "GET" or body:
        headers.append(("content-type", "application/json"))
    if extra_headers:
        headers.extend(extra_headers)
    for k, v in headers:
        hw = PbWriter()
        hw.string(1, k)
        hw.string(2, v)
        w.bytes_field(3, hw.finish())
    if body:
        w.bytes_field(4, body)
    w.bool(5, True)
    return w.finish()


def _encode_service_request(service: int, stream_id: int, app_req: bytes) -> bytes:
    fw = PbWriter()
    fw.uint64(1, stream_id)
    fw.bytes_field(2, app_req)
    sw = PbWriter()
    if service != 0:
        sw.uint64(1, service)
    sw.bytes_field(2, fw.finish())
    return sw.finish()


def _encode_noise_chunks(chunk_id: int, payload: bytes) -> list[bytes]:
    if not payload:
        w = PbWriter()
        w.uint64(1, chunk_id)
        w.uint64(2, 0)
        w.uint64(3, 1)
        return [w.finish()]
    parts = [payload[i:i + MAX_NOISE_CHUNK] for i in range(0, len(payload), MAX_NOISE_CHUNK)]
    total = len(parts)
    out = []
    for idx, part in enumerate(parts):
        w = PbWriter()
        w.uint64(1, chunk_id)
        w.uint64(2, idx)
        w.uint64(3, total)
        w.bytes_field(4, part)
        out.append(w.finish())
    return out


# =========================================================================
# 4. Hatch Gateway 凭据获取与缓存 + 原生 Noise 对话通道
# =========================================================================
def _creds_cache_key(cookie_header: str, proxy: dict | None) -> str:
    p_sig = f"{(proxy or {}).get('server', '')}|{(proxy or {}).get('username', '')}|{(proxy or {}).get('use_front_proxy', False)}"
    return hashlib.sha256(f"{cookie_header}\n{p_sig}".encode("utf-8")).hexdigest()


def fetch_gateway_creds(
    cookies: dict[str, str],
    proxy: dict | None = None,
    timeout: float = 20.0,
    force_refresh: bool = False,
) -> dict:
    """调用 Muse Hatch HTTP API 获取 VM 租约与 Noise 鉴权 Token，支持 240s 进程内缓存。"""
    cookie_header = build_cookie_header(cookies)
    if not cookie_header or "hatch_sess" not in (cookies or {}):
        raise MuseProtocolAuthError("缺少核心 Cookie hatch_sess")

    cache_key = _creds_cache_key(cookie_header, proxy)
    now = time.monotonic()
    if not force_refresh:
        with _CACHE_LOCK:
            hit = _CREDS_CACHE.get(cache_key)
            if hit and (now - hit[0]) < CREDS_CACHE_TTL:
                return dict(hit[1])

    with request_proxy_context(proxy) as proxy_opts, requests.Session() as session:
        session.trust_env = False
        base_hdr = _muse_headers(cookie_header, {"Content-Type": "application/json"})

        def _post_json(path: str, payload: dict) -> dict:
            try:
                r = session.post(
                    f"{MUSE_ORIGIN}{path}",
                    headers=base_hdr,
                    json=payload,
                    timeout=(min(10.0, timeout), timeout),
                    allow_redirects=False,
                    **proxy_opts,
                )
            except requests.RequestException as exc:
                raise MuseNativeFallback(f"Hatch 接口网络异常 ({path}): {type(exc).__name__}") from exc
            if r.status_code in (401, 403):
                raise MuseProtocolAuthError(f"Muse 会话认证失败 ({path} HTTP {r.status_code})")
            if r.status_code >= 500:
                raise MuseNativeFallback(f"Hatch 接口服务端错误 ({path} HTTP {r.status_code})")
            try:
                return r.json() if r.text else {}
            except ValueError:
                return {}

        # 1. 唤醒 VM（允许非致命错误继续尝试 lease）
        try:
            _post_json("/api/hatch/vm/wake", {"retry_count": 0})
        except MuseProtocolAuthError:
            raise
        except MuseNativeFallback:
            pass

        # 2. 申请 VM 租约
        lease = _post_json("/api/hatch/lease-vm", {"vmType": "standard"})
        if lease.get("status") != "assigned":
            lease = _post_json("/api/hatch/lease-vm", {"vmType": "hatch_vm"})
        if lease.get("status") != "assigned":
            raise MuseNativeFallback(f"VM 尚未就绪 (status={lease.get('status') or 'unknown'})")

        gateway_url = str(lease.get("gatewayUrl") or lease.get("gateway_url") or "").strip()
        vm_name = str(lease.get("vmName") or lease.get("vmId") or lease.get("vm_name") or "").strip()
        if not vm_name:
            raise MuseNativeFallback("VM 租约未返回 vmName")

        # 3. 签发 Noise 连接令牌
        tok_resp = _post_json("/api/hatch/token", {"vmAddress": gateway_url, "vmName": vm_name})
        auth_token = str(tok_resp.get("token") or tok_resp.get("authToken") or tok_resp.get("auth_token") or "").strip()
        if not auth_token:
            raise MuseNativeFallback("Hatch 未返回 auth_token")

        notary_token = str(tok_resp.get("notaryToken") or tok_resp.get("notary_token") or "").strip()
        if not notary_token:
            try:
                n_resp = _post_json("/api/hatch/noise-notary-token", {"vmName": vm_name})
                notary_token = str(n_resp.get("notaryToken") or n_resp.get("notary_token") or "").strip()
            except MuseProtocolAuthError:
                raise
            except MuseNativeFallback:
                notary_token = ""

        # Confidential VM (delegation.*) 需要浏览器侧环境证明，主动交回 CDP 引擎处理
        if notary_token.startswith("delegation."):
            raise MuseNativeFallback("分配到 Confidential VM，自动回退至 CDP 浏览器引擎")

        creds = {
            "vm_name": vm_name,
            "gateway_url": gateway_url,
            "ws_url": _validate_noise_ws_url(gateway_url),
            "auth_token": auth_token,
            "notary_token": notary_token,
        }
        with _CACHE_LOCK:
            # 简单控制缓存体积上限
            if len(_CREDS_CACHE) > 256:
                oldest = sorted(_CREDS_CACHE.items(), key=lambda kv: kv[1][0])[:64]
                for k, _ in oldest:
                    _CREDS_CACHE.pop(k, None)
            _CREDS_CACHE[cache_key] = (now, creds)
        return dict(creds)


def invalidate_gateway_creds(cookies: dict[str, str], proxy: dict | None = None):
    key = _creds_cache_key(build_cookie_header(cookies), proxy)
    with _CACHE_LOCK:
        _CREDS_CACHE.pop(key, None)


class _MuseNoiseSession:
    """一次 Muse 原生 Noise WebSocket 会话（支持自动代理隧道、分片重组与流式事件读取）。"""

    def __init__(self, creds: dict, proxy: dict | None = None, connect_timeout: float = 15.0):
        self.creds = creds
        self.proxy = proxy
        self.connect_timeout = connect_timeout
        self.ws: websocket.WebSocket | None = None
        self.noise: NoiseXXInitiator | None = None
        self._chunk_id = 0
        self._reassembly: dict[int, dict[int, bytes]] = {}
        self._reassembly_totals: dict[int, int] = {}

    def connect(self):
        if not NATIVE_PROTOCOL_AVAILABLE:
            raise MuseNativeFallback("cryptography 未安装")
        base_ws = self.creds["ws_url"]
        params = {
            "vm_id": self.creds["vm_name"],
            "auth_token": self.creds["auth_token"],
            "app_id": "hatch-web",
            "request_id": str(uuid.uuid4()),
        }
        if self.creds.get("notary_token"):
            params["notary_token"] = self.creds["notary_token"]
        ws_url = f"{base_ws}?{urllib.parse.urlencode(params)}"
        parsed = urllib.parse.urlsplit(ws_url)
        host = parsed.hostname or "hatch.metaaivm.com"
        port = int(parsed.port or 443)

        raw_sock: socket.socket | None = None
        tls_sock: ssl.SSLSocket | None = None
        try:
            raw_sock = connect_via_proxy(host, port, self.proxy, timeout=self.connect_timeout)
            raw_sock.settimeout(self.connect_timeout)
            ssl_ctx = ssl.create_default_context()
            tls_sock = ssl_ctx.wrap_socket(raw_sock, server_hostname=host)
            raw_sock = None  # tls_sock 已接管底层 socket 生命周期
            self.ws = websocket.create_connection(
                ws_url,
                socket=tls_sock,
                timeout=self.connect_timeout,
                origin=MUSE_ORIGIN,
                header=[f"User-Agent: {DEFAULT_UA}"],
            )
            tls_sock = None  # self.ws 已接管 tls_sock
        except Exception as exc:
            for s in (tls_sock, raw_sock):
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass
            raise MuseNativeFallback(f"Noise WSS 建连失败: {type(exc).__name__}") from exc

        # 执行 Noise_XX 三次握手
        try:
            self.noise = NoiseXXInitiator()
            msg1 = self.noise.write_message_1()
            self.ws.send_binary(msg1)

            self.ws.settimeout(self.connect_timeout)
            op, data = self.ws.recv_data()
            if op != websocket.ABNF.OPCODE_BINARY or not data:
                raise MuseNativeFallback("Noise 握手消息 2 非二进制帧")
            payload2 = self.noise.read_message_2(bytes(data))
            if b"confidential" in payload2.lower():
                raise MuseNativeFallback("Noise 握手返回 confidential 标识，回退 CDP")

            msg3 = self.noise.write_message_3()
            self.ws.send_binary(msg3)
        except MuseNativeFallback:
            self.close()
            raise
        except Exception as exc:
            self.close()
            raise MuseNativeFallback(f"Noise 握手失败: {type(exc).__name__}") from exc

    def send_service_request(self, service: int, stream_id: int, verb: str, path: str, body_obj: dict | None = None):
        if self.ws is None or self.noise is None:
            raise MuseNativeFallback("Noise 会话未建立")
        body_bytes = json.dumps(body_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8") if body_obj is not None else b""
        app_req = _encode_app_request(verb, path, body_bytes)
        svc_req = _encode_service_request(service, stream_id, app_req)
        self._chunk_id += 1
        for chunk in _encode_noise_chunks(self._chunk_id, svc_req):
            ct = self.noise.encrypt_transport(chunk)
            self.ws.send_binary(ct)

    def recv_service_frame(self, timeout: float = 2.0) -> tuple[int, str, Any] | None:
        """读取并解密一个完整的 ServiceResponse 帧。
        返回 (stream_id, kind, payload)：
          - kind == 'response': {'status': int, 'body': bytes, 'end_body': bool}
          - kind == 'chunk': {'data': bytes, 'end_body': bool}
          - kind == 'reset': {'code': int, 'reason': str}
        超时返回 None；连接关闭抛出 EOFError。
        """
        if self.ws is None or self.noise is None:
            raise EOFError("closed")
        self.ws.settimeout(timeout)
        while True:
            try:
                op, raw = self.ws.recv_data()
            except websocket.WebSocketTimeoutException:
                return None
            except socket.timeout:
                return None
            except websocket.WebSocketConnectionClosedException as exc:
                raise EOFError("ws_closed") from exc
            if op == websocket.ABNF.OPCODE_PING:
                try:
                    self.ws.pong(raw)
                except Exception:  # noqa: BLE001
                    pass
                continue
            if op == websocket.ABNF.OPCODE_CLOSE:
                raise EOFError("ws_closed")
            if op != websocket.ABNF.OPCODE_BINARY or not raw:
                continue

            pt = self.noise.decrypt_transport(bytes(raw))
            cid, idx, total, chunk_payload = 0, 0, 1, b""
            for fno, wt, val in pb_decode(pt):
                if fno == 1 and wt == 0:
                    cid = int(val)
                elif fno == 2 and wt == 0:
                    idx = int(val)
                elif fno == 3 and wt == 0:
                    total = max(1, int(val))
                elif fno == 4 and wt == 2:
                    chunk_payload = bytes(val)

            if total > 1:
                if cid not in self._reassembly and len(self._reassembly) >= 64:
                    # 防止异常分片长期占用内存
                    oldest_cid = next(iter(self._reassembly))
                    self._reassembly.pop(oldest_cid, None)
                    self._reassembly_totals.pop(oldest_cid, None)
                bucket = self._reassembly.setdefault(cid, {})
                bucket[idx] = chunk_payload
                self._reassembly_totals[cid] = total
                if sum(len(v) for v in bucket.values()) > 16 * 1024 * 1024:
                    self._reassembly.pop(cid, None)
                    self._reassembly_totals.pop(cid, None)
                    continue
                if len(bucket) < total:
                    continue
                assembled = b"".join(bucket.get(i, b"") for i in range(total))
                self._reassembly.pop(cid, None)
                self._reassembly_totals.pop(cid, None)
            else:
                assembled = chunk_payload

            # 解码 ServiceResponse (field 1 = service_frame)
            svc_frame = b""
            for fno, wt, val in pb_decode(assembled):
                if fno == 1 and wt == 2:
                    svc_frame = bytes(val)
                    break
            if not svc_frame:
                continue

            stream_id = 0
            resp_bytes = None
            chunk_bytes = None
            reset_bytes = None
            for fno, wt, val in pb_decode(svc_frame):
                if fno == 1 and wt == 0:
                    stream_id = int(val)
                elif fno == 3 and wt == 2:
                    resp_bytes = bytes(val)
                elif fno == 4 and wt == 2:
                    chunk_bytes = bytes(val)
                elif fno == 5 and wt == 2:
                    reset_bytes = bytes(val)

            if resp_bytes is not None:
                status, body, end_body = 0, b"", False
                for fno, wt, val in pb_decode(resp_bytes):
                    if fno == 1 and wt == 0:
                        status = int(val)
                    elif fno == 3 and wt == 2:
                        body = bytes(val)
                    elif fno == 4 and wt == 0:
                        end_body = bool(val)
                return stream_id, "response", {"status": status, "body": body, "end_body": end_body}
            if chunk_bytes is not None:
                data, end_body = b"", False
                for fno, wt, val in pb_decode(chunk_bytes):
                    if fno == 1 and wt == 2:
                        data = bytes(val)
                    elif fno == 2 and wt == 0:
                        end_body = bool(val)
                return stream_id, "chunk", {"data": data, "end_body": end_body}
            if reset_bytes is not None:
                code, reason = 0, ""
                for fno, wt, val in pb_decode(reset_bytes):
                    if fno == 1 and wt == 0:
                        code = int(val)
                    elif fno == 2 and wt == 2:
                        reason = bytes(val).decode("utf-8", "replace")
                return stream_id, "reset", {"code": code, "reason": reason}

    def close(self):
        self._reassembly.clear()
        self._reassembly_totals.clear()
        if self.ws is not None:
            try:
                self.ws.close()
            except Exception:  # noqa: BLE001
                pass
            self.ws = None


def _is_safe_approval(approval: dict) -> bool:
    """安全自动审批阀：高危破坏/支付/登出/凭据相关工具审批一律返回 False（拒绝）。"""
    blob = json.dumps(approval, ensure_ascii=False)
    return not bool(_DANGEROUS_APPROVAL_RE.search(blob))


_IDLE_ACTIVITIES = frozenset(("", "idle", "ready", "done", "completed", "finished", "stopped", "error", "failed"))


def _is_approval_activity(code: str) -> bool:
    low = (code or "").lower()
    return any(k in low for k in ("approv", "permission", "consent", "confirm"))


def _extract_done_text(ev: dict) -> str:
    """从 delta.message_done 事件的 transcript.messages 提取最后一个 assistant 回复文本。"""
    payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else ev
    parts: list[str] = []

    # 1. 标准路径：payload.transcript.messages 倒序找最后一个 assistant
    transcript = payload.get("transcript") if isinstance(payload.get("transcript"), dict) else {}
    msgs = transcript.get("messages") if isinstance(transcript.get("messages"), list) else []
    for msg in reversed(msgs):
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        content = msg.get("content")
        if isinstance(content, list):
            for p in content:
                if isinstance(p, dict) and isinstance(p.get("text"), str) and p["text"]:
                    parts.append(p["text"])
        elif isinstance(content, str) and content:
            parts.append(content)
        break

    # 2. 兼容兜底字段
    if not parts:
        for key in ("text", "content"):
            v = payload.get(key)
            if isinstance(v, str) and v.strip():
                parts.append(v)
                break
    return "".join(parts)


def _extract_pending_approvals(obj: Any) -> list[dict]:
    """兼容 Muse /approvals 返回的多种嵌套字段结构，只返回 status == pending 的项。"""
    arr = None
    if isinstance(obj, list):
        arr = obj
    elif isinstance(obj, dict):
        for k in ("pending_approvals", "pending", "approvals", "items"):
            if isinstance(obj.get(k), list):
                arr = obj[k]
                break
        if arr is None and isinstance(obj.get("data"), dict):
            d = obj["data"]
            for k in ("pending_approvals", "pending", "approvals", "items"):
                if isinstance(d.get(k), list):
                    arr = d[k]
                    break
    if not isinstance(arr, list):
        return []
    out = []
    for item in arr:
        if not isinstance(item, dict):
            continue
        st = str(item.get("status") or "pending").strip().lower()
        if st == "pending":
            out.append(item)
    return out


def chat_stream_native(
    cookies: dict[str, str],
    prompt: str,
    proxy: dict | None = None,
    timeout: int = 180,
    stop_event: threading.Event | None = None,
) -> Iterator[str]:
    """通过 Muse 原生 Noise_XX + Protobuf 通道流式对话，逐块 yield 文本增量。

    - 若任意前置/握手步骤失败且尚未产出首字，抛出 MuseNativeFallback 让上层无感降级到 CDP；
    - 若 Cookie 已失效，抛出 MuseProtocolAuthError。
    """
    if not NATIVE_PROTOCOL_AVAILABLE:
        raise MuseNativeFallback("cryptography 未安装")

    creds = fetch_gateway_creds(cookies, proxy=proxy, timeout=min(25.0, float(timeout)))
    sess = _MuseNoiseSession(creds, proxy=proxy, connect_timeout=15.0)
    try:
        try:
            sess.connect()
        except MuseNativeFallback:
            # 缓存凭据可能过期，清缓存强制重试一次
            invalidate_gateway_creds(cookies, proxy=proxy)
            creds = fetch_gateway_creds(cookies, proxy=proxy, timeout=min(20.0, float(timeout)), force_refresh=True)
            sess = _MuseNoiseSession(creds, proxy=proxy, connect_timeout=15.0)
            sess.connect()

        # Stream 1: 订阅增量事件流
        sess.send_service_request(SERVICE_DAEMON, 1, "POST", "/chat/subscribe", {"delta_stream": True})

        # Stream 2: 发送对话消息
        node_id = str(uuid.uuid4())
        chat_payload = {
            "items": [{"type": "text", "text": prompt}],
            "node_id": node_id,
            "capabilities": ["delta_stream"],
        }
        sess.send_service_request(SERVICE_DAEMON, 2, "POST", "/chat/stream", chat_payload)

        deadline = time.monotonic() + max(20.0, float(timeout))
        first_token_deadline = min(deadline, time.monotonic() + 35.0)
        import codecs
        utf8_dec = codecs.getincrementaldecoder("utf-8")(errors="replace")
        ndjson_buf = ""
        sent_text = ""
        got_first = False
        cur_msg_has_text = False
        need_para_sep = False
        saw_message_done = False
        last_activity_code = ""
        settle_deadline: float | None = None
        next_stream_id = 3
        approval_streams: dict[int, bytearray] = {}
        decided_approvals: set[str] = set()
        last_approval_poll = 0.0

        while time.monotonic() < deadline:
            if stop_event is not None and stop_event.is_set():
                return
            now_mono = time.monotonic()
            if not got_first and now_mono >= first_token_deadline:
                raise MuseNativeFallback("原生 Noise 通道等待首字超时")
            if settle_deadline is not None and now_mono >= settle_deadline and got_first:
                return

            wait_sec = min(0.5, max(0.05, deadline - now_mono))
            if settle_deadline is not None:
                wait_sec = min(wait_sec, max(0.05, settle_deadline - now_mono))
            try:
                frame = sess.recv_service_frame(timeout=wait_sec)
            except EOFError as exc:
                if not got_first:
                    raise MuseNativeFallback("原生 Noise 连接在首字前关闭") from exc
                break
            except Exception as exc:
                if not got_first:
                    raise MuseNativeFallback(f"原生 Noise 读取异常: {type(exc).__name__}") from exc
                break

            if frame is None:
                continue

            stream_id, kind, data = frame

            # 处理 Sentinel 审批列表查询响应
            if stream_id in approval_streams:
                if kind == "response":
                    approval_streams[stream_id].extend(data.get("body") or b"")
                    done_ap = bool(data.get("end_body"))
                elif kind == "chunk":
                    approval_streams[stream_id].extend(data.get("data") or b"")
                    done_ap = bool(data.get("end_body"))
                else:
                    approval_streams.pop(stream_id, None)
                    continue
                if done_ap:
                    raw_ap = bytes(approval_streams.pop(stream_id, b""))
                    try:
                        ap_obj = json.loads(raw_ap.decode("utf-8", "ignore"))
                        for ap in _extract_pending_approvals(ap_obj):
                            aid = str(ap.get("approval_id") or ap.get("id") or "").strip()
                            if not aid or aid in decided_approvals:
                                continue
                            decided_approvals.add(aid)
                            # 对齐 Muse Sentinel 协议：安全操作放行一次 (allow_once)，高危操作拒绝 (deny)
                            decision = "allow_once" if _is_safe_approval(ap) else "deny"
                            sess.send_service_request(
                                SERVICE_SENTINEL,
                                next_stream_id,
                                "POST",
                                f"/approvals/{urllib.parse.quote(aid, safe='')}/decide",
                                {"decision": decision},
                            )
                            next_stream_id += 1
                    except Exception:  # noqa: BLE001
                        pass
                continue

            # /chat/stream 应答检查
            if stream_id == 2:
                if kind == "response" and int(data.get("status") or 200) >= 400:
                    st = int(data.get("status") or 500)
                    if st in (401, 403):
                        raise MuseProtocolAuthError(f"原生通道鉴权拒绝 (HTTP {st})")
                    if not got_first:
                        raise MuseNativeFallback(f"/chat/stream 返回 HTTP {st}")
                elif kind == "reset" and not got_first:
                    raise MuseNativeFallback(f"/chat/stream 被重置: {data.get('reason') or data.get('code')}")
                continue

            # Stream 1: /chat/subscribe NDJSON 增量事件
            if stream_id != 1:
                continue
            if kind == "reset":
                if not got_first:
                    raise MuseNativeFallback(f"/chat/subscribe 被重置: {data.get('reason') or data.get('code')}")
                break
            if kind == "response":
                st = int(data.get("status") or 200)
                if st in (401, 403):
                    raise MuseProtocolAuthError(f"原生订阅鉴权拒绝 (HTTP {st})")
                if st >= 400 and not got_first:
                    raise MuseNativeFallback(f"/chat/subscribe 返回 HTTP {st}")
                chunk_bytes = data.get("body") or b""
            else:
                chunk_bytes = data.get("data") or b""

            if chunk_bytes:
                ndjson_buf += utf8_dec.decode(chunk_bytes, final=False)
                while "\n" in ndjson_buf:
                    line, ndjson_buf = ndjson_buf.split("\n", 1)
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(ev, dict):
                        continue
                    ev_type = str(ev.get("event") or ev.get("type") or "").strip()
                    payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}

                    if ev_type == "delta.message_start":
                        cur_msg_has_text = False
                        settle_deadline = None
                    elif ev_type == "delta.text_append":
                        txt = payload.get("text")
                        if isinstance(txt, str) and txt:
                            out_chunk = ("\n\n" + txt) if (need_para_sep and sent_text.strip()) else txt
                            need_para_sep = False
                            cur_msg_has_text = True
                            settle_deadline = None
                            got_first = True
                            sent_text += out_chunk
                            yield out_chunk
                    elif ev_type == "delta.message_done":
                        saw_message_done = True
                        if not cur_msg_has_text:
                            full_txt = _extract_done_text(ev)
                            if full_txt and full_txt.strip() != sent_text.strip():
                                out_chunk = ("\n\n" + full_txt) if sent_text.strip() else full_txt
                                got_first = True
                                sent_text += out_chunk
                                yield out_chunk
                        if sent_text.strip():
                            need_para_sep = True
                            if last_activity_code in _IDLE_ACTIVITIES:
                                settle_deadline = time.monotonic() + 1.8
                    elif ev_type == "agent.status":
                        code = str(payload.get("activity_code") or payload.get("status") or "").strip().lower()
                        last_activity_code = code
                        if _is_approval_activity(code) and (time.monotonic() - last_approval_poll) >= 1.5:
                            last_approval_poll = time.monotonic()
                            ap_sid = next_stream_id
                            next_stream_id += 1
                            approval_streams[ap_sid] = bytearray()
                            sess.send_service_request(SERVICE_SENTINEL, ap_sid, "GET", "/approvals")
                        elif code in _IDLE_ACTIVITIES and saw_message_done and got_first:
                            return
                        elif code and code != "waiting_for_subagents":
                            settle_deadline = None
                    elif ev_type in ("error", "chat.error"):
                        msg = str(payload.get("message") or ev.get("message") or "Muse 原生通道错误")
                        if not got_first:
                            raise MuseNativeFallback(msg)
                        return

            if data.get("end_body"):
                break

        if not got_first:
            raise MuseNativeFallback("原生 Noise 通道未收到任何文本增量")
    finally:
        sess.close()


# =========================================================================
# 5. .meta.com Cookie 自动识别真实邮箱
# =========================================================================
_EMAIL_RE = re.compile(r"\b([A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9.\-]{2,120}\.[A-Za-z]{2,16})\b")
_META_EMAIL_FIELD_RE = re.compile(
    r'"(?:email|email_address|emailAddress|contact_point|confirmed_email|raw_email|display_email)"\s*:\s*"([^"\\]{4,120}@[^"\\]{3,120})"',
    re.I,
)
_IGNORED_EMAIL_DOMAINS = (
    "meta.com", "facebook.com", "fb.com", "fbcdn.net", "instagram.com",
    "example.com", "example.org", "sentry.io", "w3.org", "schema.org",
    "muse.ai", "metaaivm.com", "whatsapp.com", "oculus.com",
)
_META_COOKIE_KEYS = ("c_user", "xs", "datr", "sb", "fr", "wd", "presence", "m_page_voice", "i_user")


def _is_valid_user_email(email: str) -> bool:
    s = (email or "").strip().lower()
    if not s or "@" not in s or len(s) > 160:
        return False
    if not re.fullmatch(r"[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,16}", s):
        return False
    local, domain = s.rsplit("@", 1)
    if not local or ".." in local or ".." in domain:
        return False
    # 过滤静态文件名误匹配（如 icon@2x.png）
    if domain.endswith((".png", ".jpg", ".jpeg", ".svg", ".webp", ".gif", ".js", ".css")):
        return False
    for bad in _IGNORED_EMAIL_DOMAINS:
        if domain == bad or domain.endswith("." + bad):
            return False
    return True


def has_meta_cookies(cookies: dict[str, str] | None) -> bool:
    if not isinstance(cookies, dict):
        return False
    return bool(cookies.get("c_user") and cookies.get("xs"))


def extract_meta_cookies_from_text(raw_text: str) -> dict[str, str]:
    """从粘贴的 EditThisCookie JSON / Netscape cookies.txt / Cookie Header 中分离出 .meta.com 会话 Cookie。"""
    text = (raw_text or "").strip()
    if not text:
        return {}
    out: dict[str, str] = {}

    # 1. JSON 数组（EditThisCookie / Cookie-Editor 导出格式，带 domain 字段）
    if text.startswith("[") or text.startswith("{"):
        try:
            obj = json.loads(text)
            items = obj if isinstance(obj, list) else (obj.get("cookies") if isinstance(obj, dict) else None)
            if isinstance(items, list):
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    dom = str(item.get("domain") or "").lower().lstrip(".")
                    name = str(item.get("name") or "").strip()
                    val = str(item.get("value") or "").strip()
                    if not name or not val:
                        continue
                    if dom == "meta.com" or dom.endswith(".meta.com") or dom == "facebook.com" or dom.endswith(".facebook.com"):
                        out[name] = val
                if out:
                    return out
        except Exception:  # noqa: BLE001
            pass

    # 2. Netscape cookies.txt（7 列制表符分隔，第 0 列为域名）
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        parts = s.split("\t")
        if len(parts) >= 7:
            dom = parts[0].lower().lstrip(".")
            if dom == "meta.com" or dom.endswith(".meta.com") or dom == "facebook.com" or dom.endswith(".facebook.com"):
                name, val = parts[5].strip(), parts[6].strip()
                if name and val:
                    out[name] = val
    if out:
        return out

    # 3. 混合分号 Cookie Header（如果同时包含 c_user 和 xs）
    if "c_user=" in text and "xs=" in text:
        for seg in re.split(r"[;\n]", text):
            seg = seg.strip()
            if "=" not in seg:
                continue
            k, v = seg.split("=", 1)
            k = k.strip()
            v = v.strip()
            if k in _META_COOKIE_KEYS and v:
                out[k] = v
    return out


def fetch_meta_email_http(
    meta_cookies: dict[str, str] | None,
    muse_cookies: dict[str, str] | None = None,
    proxy: dict | None = None,
    timeout: float = 10.0,
) -> str | None:
    """尝试从 Muse 会话或 accountscenter.meta.com 自动提取真实账号邮箱（不打开浏览器）。

    优先检查 Muse /api/session（如果本身返回了 email），再在存在 .meta.com 登录态
    (c_user + xs) 时请求 https://accountscenter.meta.com/ 提取真实邮箱。
    """
    with request_proxy_context(proxy) as proxy_opts, requests.Session() as session:
        session.trust_env = False

        # 1. 若有 muse.ai cookies，先顺带检查 /api/session（极轻、零额外域名）
        if muse_cookies and muse_cookies.get("hatch_sess"):
            ck_hdr = build_cookie_header(muse_cookies)
            try:
                r = session.get(
                    f"{MUSE_ORIGIN}/api/session",
                    headers=_muse_headers(ck_hdr),
                    timeout=(min(5.0, timeout), min(8.0, timeout)),
                    allow_redirects=False,
                    **proxy_opts,
                )
                if r.status_code == 200 and r.text:
                    m = _META_EMAIL_FIELD_RE.search(r.text)
                    if m and _is_valid_user_email(m.group(1)):
                        return m.group(1).strip()
            except requests.RequestException:
                pass

        # 2. 若有 .meta.com cookies（c_user + xs），查 accountscenter.meta.com
        if not has_meta_cookies(meta_cookies):
            return None
        meta_hdr = build_cookie_header(meta_cookies)
        headers = {
            "User-Agent": DEFAULT_UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Cookie": meta_hdr,
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Dest": "document",
        }
        urls = (
            "https://accountscenter.meta.com/personal_info/contact_points",
            "https://accountscenter.meta.com/",
        )
        for url in urls:
            try:
                r = session.get(
                    url,
                    headers=headers,
                    timeout=(min(6.0, timeout), timeout),
                    allow_redirects=True,
                    **proxy_opts,
                )
                if r.status_code != 200 or not r.text:
                    continue
                # 仅信任最终仍在 meta.com 域下的页面
                final_host = (urllib.parse.urlsplit(r.url).hostname or "").lower()
                if not (final_host == "meta.com" or final_host.endswith(".meta.com")):
                    continue
                body = r.text
                # 处理 HTML / JS unicode 转义的 \u0040 (@)
                if "\\u0040" in body:
                    body = body.replace("\\u0040", "@")
                for m in _META_EMAIL_FIELD_RE.finditer(body):
                    cand = m.group(1).strip()
                    if _is_valid_user_email(cand):
                        return cand
                # 退一步在 contact_point / email 关键词附近找邮箱
                for m in _EMAIL_RE.finditer(body):
                    cand = m.group(1).strip()
                    if not _is_valid_user_email(cand):
                        continue
                    ctx = body[max(0, m.start() - 80): min(len(body), m.end() + 40)].lower()
                    if any(k in ctx for k in ("email", "contact", "account", "login", "primary")):
                        return cand
            except requests.RequestException:
                continue
    return None
