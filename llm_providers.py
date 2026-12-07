"""Muse Hub 外部大模型 API 中心（支持 OpenAI 兼容 / Anthropic / Gemini + 内置 Muse 账号池）。

特性：
1. 持久化至 data/llm_providers.json（原子写 + 0600 权限），返回前端时自动脱敏 API Key。
2. 内置常见厂商一键预设（DeepSeek / OpenAI / Anthropic / Gemini / OpenRouter / 硅基流动 / 火山方舟 / 智谱 / Ollama）。
3. 统一同步调用 + 流式 SSE 增量调用，自动分离推理模型的思维链（reasoning_content / <think>）与正文。
4. 支持多模态 Vision 图片输入（读取画布参考图做看图反推 / 废片诊断）。
5. 支持一键拉取远程 /models 列表与连通性延迟检测。
"""
from __future__ import annotations

import base64
import ipaddress
import json
import mimetypes
import os
import re
import secrets
import socket
import tempfile
import threading
import time
import urllib.parse
from typing import Any, Iterator

import requests


_BLOCKED_METADATA_HOSTS = {
    "169.254.169.254",
    "metadata.google.internal",
    "metadata.goog",
    "100.100.100.200",
}


def _validate_provider_url(url: str) -> str:
    """拦截云元数据地址（169.254.0.0/16、fe80::/10、metadata.*）与非法协议，防范 SSRF。"""
    u = (url or "").strip()
    parsed = urllib.parse.urlsplit(u)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("API Base URL 必须为合法的 http:// 或 https:// 地址")
    host = parsed.hostname.strip().lower()
    if host in _BLOCKED_METADATA_HOSTS or host.endswith(".internal"):
        raise ValueError("已拦截受保护的云元数据或内部地址")
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
            raise ValueError("已拦截链路本地或保留网段地址")
    except ValueError as exc:
        if "已拦截" in str(exc):
            raise
        # 域名解析预检，防止解析至 169.254.0.0/16 等云元数据段
        try:
            for info in socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM):
                addr = info[4][0]
                ip = ipaddress.ip_address(addr)
                if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
                    raise ValueError("目标域名解析至受保护的链路本地/云元数据地址，已拒绝请求")
        except socket.gaierror:
            pass
    return u


def _safe_model_segment(model: str) -> str:
    m = (model or "").strip()
    if not m or ".." in m or "/" in m or "\\" in m or "?" in m or "#" in m:
        raise ValueError("无效的模型名称")
    return urllib.parse.quote(m, safe=".-_:")


BUILTIN_MUSE_PROVIDER_ID = "builtin_muse"

PROVIDER_PRESETS: list[dict[str, Any]] = [
    {
        "preset_id": "deepseek",
        "name": "DeepSeek 官方",
        "protocol": "openai",
        "base_url": "https://api.deepseek.com/v1",
        "models": ["deepseek-chat", "deepseek-reasoner"],
        "hint": "性价比极高的中文导演与推理优化模型，推荐 deepseek-chat / deepseek-reasoner",
    },
    {
        "preset_id": "openai",
        "name": "OpenAI 官方 / 中转",
        "protocol": "openai",
        "base_url": "https://api.openai.com/v1",
        "models": ["gpt-4o", "gpt-4.1", "gpt-4.1-mini", "o4-mini"],
        "hint": "支持多模态看图反推与复杂分镜规划，亦兼容各类 OneAPI / NewAPI 中转站",
    },
    {
        "preset_id": "anthropic",
        "name": "Anthropic Claude 原生",
        "protocol": "anthropic",
        "base_url": "https://api.anthropic.com",
        "models": ["claude-sonnet-4-5", "claude-3-7-sonnet-20250219", "claude-3-5-haiku-20241022"],
        "hint": "极佳的影视叙事与细腻中文镜头描述能力，支持多模态看图",
    },
    {
        "preset_id": "gemini",
        "name": "Google Gemini 原生",
        "protocol": "gemini",
        "base_url": "https://generativelanguage.googleapis.com",
        "models": ["gemini-2.5-pro", "gemini-2.5-flash"],
        "hint": "超长上下文与强悍多模态视觉理解，适合长篇分镜连续创作",
    },
    {
        "preset_id": "openrouter",
        "name": "OpenRouter 聚合",
        "protocol": "openai",
        "base_url": "https://openrouter.ai/api/v1",
        "models": ["anthropic/claude-sonnet-4", "google/gemini-2.5-pro", "openai/gpt-4o", "deepseek/deepseek-chat-v3-0324"],
        "hint": "一个 Key 自由切换全球主流闭源与开源模型",
    },
    {
        "preset_id": "siliconflow",
        "name": "硅基流动 SiliconFlow",
        "protocol": "openai",
        "base_url": "https://api.siliconflow.cn/v1",
        "models": ["deepseek-ai/DeepSeek-V3", "deepseek-ai/DeepSeek-R1", "Qwen/Qwen2.5-VL-72B-Instruct"],
        "hint": "国内直连高速节点，内置 Qwen-VL 视觉模型与 DeepSeek 满血版",
    },
    {
        "preset_id": "volcengine",
        "name": "火山方舟 Doubao",
        "protocol": "openai",
        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "models": ["doubao-1-5-pro-32k-250115", "deepseek-r1-250120"],
        "hint": "字节火山引擎方舟平台，兼容推理接入点 Endpoint ID",
    },
    {
        "preset_id": "zhipu",
        "name": "智谱清言 GLM",
        "protocol": "openai",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "models": ["glm-4-plus", "glm-4v-plus", "glm-4-flash"],
        "hint": "国内直连，glm-4v-plus 支持看图反推，glm-4-flash 极速低成本",
    },
    {
        "preset_id": "ollama",
        "name": "Ollama / LM Studio 本地模型",
        "protocol": "openai",
        "base_url": "http://127.0.0.1:11434/v1",
        "models": ["qwen2.5:14b", "llama3.2-vision:11b"],
        "hint": "零费用离线本地大模型（API Key 可留空）",
    },
    {
        "preset_id": "custom",
        "name": "自定义 OpenAI 兼容中转",
        "protocol": "openai",
        "base_url": "",
        "models": [],
        "hint": "任意支持 /v1/chat/completions 的第三方聚合网关或自建中转站",
    },
]

_VALID_PROTOCOLS = {"openai", "anthropic", "gemini"}


def _atomic_write_json(path: str, payload: dict[str, Any]):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".llm-providers-", suffix=".tmp", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def mask_api_key(key: str) -> str:
    """脱敏显示 API Key，前端绝不回显完整明文密钥。"""
    s = (key or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "*" * len(s)
    return f"{s[:4]}***{s[-4:]}"


def _clean_models(models: Any) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    if isinstance(models, str):
        raw_list = re.split(r"[\n,;]+", models)
    elif isinstance(models, list):
        raw_list = models
    else:
        raw_list = []
    for item in raw_list:
        m = str(item or "").strip()
        if m and m not in seen:
            seen.add(m)
            out.append(m[:160])
    return out[:200]


def _normalize_base_url(url: str, protocol: str) -> str:
    u = (url or "").strip().rstrip("/")
    if not u:
        return ""
    if not re.match(r"^https?://", u, re.I):
        u = "https://" + u
    if protocol == "openai":
        for suffix in ("/chat/completions", "/completions", "/models"):
            if u.endswith(suffix):
                u = u[: -len(suffix)].rstrip("/")
    elif protocol == "anthropic":
        if u.endswith("/v1/messages"):
            u = u[: -len("/v1/messages")].rstrip("/")
    return u


def _proxies_dict(proxy_url: str | None) -> dict[str, str] | None:
    p = (proxy_url or "").strip()
    if not p:
        return None
    return {"http": p, "https": p}


def _file_to_data_url(path: str) -> tuple[str, str]:
    """将本地图片文件编码为 (mime, base64_data)，单图上限 8 MiB。"""
    if not path or not os.path.isfile(path):
        return "", ""
    size = os.path.getsize(path)
    if size <= 0 or size > 8 * 1024 * 1024:
        return "", ""
    mime = mimetypes.guess_type(path)[0] or "image/png"
    if not mime.startswith("image/"):
        return "", ""
    with open(path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("ascii")
    return mime, b64


def _split_think_tags(text: str) -> tuple[str, str]:
    """将部分 OpenAI 兼容中转内联在正文中的 <think>...</think> 拆分为 (reasoning, content)。"""
    if not text or "<think>" not in text:
        return "", text
    thoughts: list[str] = []

    def _repl(m: re.Match) -> str:
        t = (m.group(1) or "").strip()
        if t:
            thoughts.append(t)
        return ""

    cleaned = re.sub(r"<think>([\s\S]*?)</think>", _repl, text, flags=re.I).strip()
    return "\n\n".join(thoughts), cleaned


class LLMProviderStore:
    """外部大模型渠道注册表与持久化仓库。"""

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.RLock()
        self._providers: dict[str, dict[str, Any]] = {}
        self._defaults: dict[str, Any] = {
            "chat_provider_id": BUILTIN_MUSE_PROVIDER_ID,
            "chat_model": "muse-spark",
            "enhance_provider_id": BUILTIN_MUSE_PROVIDER_ID,
            "enhance_model": "muse-spark",
        }
        self._load()

    def _load(self):
        if not os.path.isfile(self.path):
            return
        try:
            with open(self.path, encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                provs = raw.get("providers")
                if isinstance(provs, dict):
                    self._providers = provs
                defs = raw.get("defaults")
                if isinstance(defs, dict):
                    self._defaults.update(defs)
        except Exception:  # noqa: BLE001
            pass

    def _save(self):
        _atomic_write_json(
            self.path,
            {
                "providers": self._providers,
                "defaults": self._defaults,
                "updated_at": int(time.time()),
            },
        )

    def _public_view(self, p: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": p["id"],
            "name": p.get("name") or "未命名渠道",
            "protocol": p.get("protocol") or "openai",
            "base_url": p.get("base_url") or "",
            "api_key_masked": mask_api_key(p.get("api_key") or ""),
            "has_api_key": bool((p.get("api_key") or "").strip()),
            "models": list(p.get("models") or []),
            "enabled": bool(p.get("enabled", True)),
            "use_proxy": bool(p.get("use_proxy", False)),
            "supports_vision": bool(p.get("supports_vision", True)),
            "timeout": int(p.get("timeout") or 90),
            "note": p.get("note") or "",
            "created_at": p.get("created_at"),
            "updated_at": p.get("updated_at"),
            "builtin": False,
        }

    def list_public(self) -> dict[str, Any]:
        with self._lock:
            builtin = {
                "id": BUILTIN_MUSE_PROVIDER_ID,
                "name": "Muse 内置账号池（零额外费用保底）",
                "protocol": "muse_builtin",
                "base_url": "local://muse-pool",
                "api_key_masked": "内置已就绪",
                "has_api_key": True,
                "models": ["muse-spark"],
                "enabled": True,
                "use_proxy": False,
                "supports_vision": True,
                "timeout": 90,
                "note": "直接复用当前 Muse Hub 健康账号池，未配外部 API 时自动生效",
                "builtin": True,
            }
            items = [builtin]
            ordered = sorted(
                self._providers.values(),
                key=lambda x: int(x.get("created_at") or 0),
            )
            items.extend(self._public_view(p) for p in ordered)
            return {
                "providers": items,
                "defaults": dict(self._defaults),
                "presets": PROVIDER_PRESETS,
            }

    def get_raw(self, pid: str) -> dict[str, Any] | None:
        with self._lock:
            p = self._providers.get(pid)
            return json.loads(json.dumps(p)) if p else None

    def get_defaults(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._defaults)

    def create(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("参数格式错误")
        name = str(payload.get("name") or "").strip()[:60]
        if not name:
            raise ValueError("请填写 API 渠道名称")
        protocol = str(payload.get("protocol") or "openai").strip().lower()
        if protocol not in _VALID_PROTOCOLS:
            raise ValueError("协议仅支持 openai / anthropic / gemini")
        base_url = _normalize_base_url(str(payload.get("base_url") or ""), protocol)
        if not base_url:
            raise ValueError("请填写有效的 Base URL")
        api_key = str(payload.get("api_key") or "").strip()
        models = _clean_models(payload.get("models"))
        now = int(time.time())
        pid = f"llm_{secrets.token_hex(5)}"
        item = {
            "id": pid,
            "name": name,
            "protocol": protocol,
            "base_url": base_url,
            "api_key": api_key,
            "models": models,
            "enabled": bool(payload.get("enabled", True)),
            "use_proxy": bool(payload.get("use_proxy", False)),
            "supports_vision": bool(payload.get("supports_vision", True)),
            "timeout": max(15, min(300, int(payload.get("timeout") or 90))),
            "note": str(payload.get("note") or "").strip()[:200],
            "created_at": now,
            "updated_at": now,
        }
        with self._lock:
            self._providers[pid] = item
            # 若此前仍为内置默认且新渠道配了模型，自动设为默认对话与优化引擎，开箱即用
            if models and self._defaults.get("chat_provider_id") == BUILTIN_MUSE_PROVIDER_ID:
                self._defaults["chat_provider_id"] = pid
                self._defaults["chat_model"] = models[0]
            if models and self._defaults.get("enhance_provider_id") == BUILTIN_MUSE_PROVIDER_ID:
                self._defaults["enhance_provider_id"] = pid
                self._defaults["enhance_model"] = models[0]
            self._save()
            return self._public_view(item)

    def update(self, pid: str, payload: dict[str, Any]) -> dict[str, Any]:
        if pid == BUILTIN_MUSE_PROVIDER_ID:
            raise ValueError("内置 Muse 账号池无需编辑")
        with self._lock:
            p = self._providers.get(pid)
            if not p:
                raise KeyError("API 渠道不存在")
            if "name" in payload and str(payload["name"] or "").strip():
                p["name"] = str(payload["name"]).strip()[:60]
            if "protocol" in payload:
                proto = str(payload["protocol"] or "openai").strip().lower()
                if proto not in _VALID_PROTOCOLS:
                    raise ValueError("协议仅支持 openai / anthropic / gemini")
                p["protocol"] = proto
            if "base_url" in payload:
                bu = _normalize_base_url(str(payload["base_url"] or ""), p["protocol"])
                if not bu:
                    raise ValueError("Base URL 不能为空")
                p["base_url"] = bu
            # api_key 留空表示保留原密钥；传 clear_api_key=True 才清空
            if payload.get("clear_api_key"):
                p["api_key"] = ""
            elif "api_key" in payload and str(payload["api_key"] or "").strip():
                raw_k = str(payload["api_key"]).strip()
                if "***" not in raw_k:
                    p["api_key"] = raw_k
            if "models" in payload:
                p["models"] = _clean_models(payload["models"])
            if "enabled" in payload:
                p["enabled"] = bool(payload["enabled"])
            if "use_proxy" in payload:
                p["use_proxy"] = bool(payload["use_proxy"])
            if "supports_vision" in payload:
                p["supports_vision"] = bool(payload["supports_vision"])
            if "timeout" in payload and payload["timeout"] is not None:
                try:
                    p["timeout"] = max(15, min(300, int(payload["timeout"])))
                except (TypeError, ValueError):
                    pass
            if "note" in payload:
                p["note"] = str(payload["note"] or "").strip()[:200]
            p["updated_at"] = int(time.time())
            self._save()
            return self._public_view(p)

    def delete(self, pid: str) -> bool:
        if pid == BUILTIN_MUSE_PROVIDER_ID:
            raise ValueError("内置 Muse 账号池不可删除")
        with self._lock:
            if pid not in self._providers:
                return False
            self._providers.pop(pid, None)
            if self._defaults.get("chat_provider_id") == pid:
                self._defaults["chat_provider_id"] = BUILTIN_MUSE_PROVIDER_ID
                self._defaults["chat_model"] = "muse-spark"
            if self._defaults.get("enhance_provider_id") == pid:
                self._defaults["enhance_provider_id"] = BUILTIN_MUSE_PROVIDER_ID
                self._defaults["enhance_model"] = "muse-spark"
            self._save()
            return True

    def set_defaults(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            for key_p, key_m in (("chat_provider_id", "chat_model"), ("enhance_provider_id", "enhance_model")):
                if key_p in payload:
                    pid = str(payload.get(key_p) or BUILTIN_MUSE_PROVIDER_ID).strip()
                    if pid != BUILTIN_MUSE_PROVIDER_ID and pid not in self._providers:
                        raise ValueError(f"指定的渠道不存在: {pid}")
                    self._defaults[key_p] = pid
                if key_m in payload:
                    m = str(payload.get(key_m) or "").strip()[:160]
                    self._defaults[key_m] = m or ("muse-spark" if self._defaults[key_p] == BUILTIN_MUSE_PROVIDER_ID else "")
            self._save()
            return dict(self._defaults)

    def resolve_selection(self, provider_id: str | None = None, model: str | None = None,
                          purpose: str = "chat") -> tuple[dict[str, Any] | None, str]:
        """解析最终要使用的 (raw_provider_or_None_for_builtin, model_name)。"""
        with self._lock:
            def_p = self._defaults.get("enhance_provider_id" if purpose == "enhance" else "chat_provider_id")
            def_m = self._defaults.get("enhance_model" if purpose == "enhance" else "chat_model")
            pid = (provider_id or def_p or BUILTIN_MUSE_PROVIDER_ID).strip()
            mdl = (model or def_m or "").strip()
            if pid == BUILTIN_MUSE_PROVIDER_ID:
                return None, (mdl or "muse-spark")
            prov = self._providers.get(pid)
            if not prov or not prov.get("enabled", True):
                return None, "muse-spark"
            if not mdl:
                models = prov.get("models") or []
                mdl = models[0] if models else ""
            return json.loads(json.dumps(prov)), mdl


# =====================================================================
# 远程模型拉取、连通性检测与统一流式/非流式推理客户端
# =====================================================================

def _openai_url_candidates(base_url: str, suffix: str) -> list[str]:
    """兼容用户忘记写 /v1 的自定义 OpenAI 兼容中转站，404 时自动尝试补 /v1。"""
    u = _normalize_base_url(base_url, "openai")
    cands = [f"{u}{suffix}"]
    if not re.search(r"/(?:v\d+|api/paas/v\d+|compatible-mode/v\d+|openai)$", u, re.I):
        cands.append(f"{u}/v1{suffix}")
    return cands


def _iter_utf8_lines(resp: requests.Response) -> Iterator[str]:
    """强制按 UTF-8 解码 SSE 字节流，彻底避免 requests 对无 charset 响应默认按 Latin-1 解码导致中文乱码。"""
    for raw in resp.iter_lines(decode_unicode=False):
        if raw is None:
            continue
        if isinstance(raw, bytes):
            yield raw.decode("utf-8", errors="replace")
        else:
            yield str(raw)


def _extract_delta_text(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, str):
        return val
    if isinstance(val, list):
        parts = []
        for item in val:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("text"):
                parts.append(str(item["text"]))
        return "".join(parts)
    return str(val)


def fetch_provider_models(provider: dict[str, Any], proxy_url: str | None = None) -> list[str]:
    """向外部 API 拉取可用模型列表。"""
    protocol = (provider.get("protocol") or "openai").lower()
    base_url = _validate_provider_url(_normalize_base_url(provider.get("base_url") or "", protocol))
    api_key = (provider.get("api_key") or "").strip()
    proxies = _proxies_dict(proxy_url if provider.get("use_proxy") else None)
    timeout = min(30, int(provider.get("timeout") or 30))

    if protocol == "openai":
        headers = {"Accept": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        last_err = ""
        resp = None
        for url in _openai_url_candidates(base_url, "/models"):
            resp = requests.get(url, headers=headers, timeout=timeout, proxies=proxies, allow_redirects=False)
            if resp.status_code < 400:
                break
            last_err = f"HTTP {resp.status_code}: {resp.text[:240]}"
            if resp.status_code not in (404, 405):
                break
        if resp is None or resp.status_code >= 400:
            raise RuntimeError(last_err or "拉取模型失败")
        data = resp.json()
        raw_items = data.get("data") if isinstance(data, dict) else (data if isinstance(data, list) else [])
        models = []
        for it in raw_items or []:
            mid = it.get("id") if isinstance(it, dict) else str(it)
            if mid:
                models.append(str(mid).strip())
        return sorted(set(models))[:300]

    if protocol == "gemini":
        url = f"{base_url}/v1beta/models"
        headers = {"Accept": "application/json"}
        if api_key:
            headers["x-goog-api-key"] = api_key
        resp = requests.get(url, headers=headers, timeout=timeout, proxies=proxies, allow_redirects=False)
        if resp.status_code >= 400:
            raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:240]}")
        data = resp.json()
        models = []
        for it in data.get("models") or []:
            name = str(it.get("name") or "")
            methods = it.get("supportedGenerationMethods") or []
            if name.startswith("models/"):
                name = name[len("models/"):]
            if name and (not methods or "generateContent" in methods):
                models.append(name)
        return sorted(set(models))[:200]

    if protocol == "anthropic":
        url = f"{base_url}/v1/models"
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "Accept": "application/json",
        }
        resp = requests.get(url, headers=headers, timeout=timeout, proxies=proxies, allow_redirects=False)
        if resp.status_code >= 400:
            raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:240]}")
        data = resp.json()
        models = [str(it.get("id")).strip() for it in (data.get("data") or []) if isinstance(it, dict) and it.get("id")]
        return sorted(set(models))[:120]

    raise RuntimeError(f"不支持的协议: {protocol}")


def _build_openai_messages(messages: list[dict[str, Any]], system_prompt: str,
                           supports_vision: bool = True) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if system_prompt:
        out.append({"role": "system", "content": system_prompt})
    for m in messages:
        role = m.get("role") or "user"
        text = str(m.get("content") or "")
        images = m.get("image_paths") or []
        if role == "user" and supports_vision and images:
            parts: list[dict[str, Any]] = []
            if text:
                parts.append({"type": "text", "text": text})
            for p in images[:4]:
                mime, b64 = _file_to_data_url(p)
                if b64:
                    parts.append({
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime};base64,{b64}", "detail": "auto"},
                    })
            out.append({"role": "user", "content": parts if len(parts) > 1 or (parts and parts[0]["type"] == "image_url") else text})
        else:
            out.append({"role": role, "content": text})
    return out


def _build_anthropic_messages(messages: list[dict[str, Any]], supports_vision: bool = True) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for m in messages:
        role = "assistant" if m.get("role") == "assistant" else "user"
        text = str(m.get("content") or "")
        images = m.get("image_paths") or []
        if role == "user" and supports_vision and images:
            blocks: list[dict[str, Any]] = []
            for p in images[:4]:
                mime, b64 = _file_to_data_url(p)
                if b64:
                    blocks.append({
                        "type": "image",
                        "source": {"type": "base64", "media_type": mime, "data": b64},
                    })
            if text:
                blocks.append({"type": "text", "text": text})
            out.append({"role": "user", "content": blocks or text})
        else:
            out.append({"role": role, "content": text})
    return out


def _build_gemini_contents(messages: list[dict[str, Any]], supports_vision: bool = True) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for m in messages:
        role = "model" if m.get("role") == "assistant" else "user"
        text = str(m.get("content") or "")
        images = m.get("image_paths") or []
        parts: list[dict[str, Any]] = []
        if role == "user" and supports_vision and images:
            for p in images[:4]:
                mime, b64 = _file_to_data_url(p)
                if b64:
                    parts.append({"inline_data": {"mime_type": mime, "data": b64}})
        if text:
            parts.append({"text": text})
        if parts:
            out.append({"role": role, "parts": parts})
    return out


def _apply_openai_thinking(body: dict[str, Any], model: str, reasoning_effort: str) -> bool:
    """按模型与思考强度注入 OpenAI 兼容思考参数；返回是否注入了思考相关字段。"""
    eff = (reasoning_effort or "auto").strip().lower()
    if eff == "auto":
        return False
    m_low = (model or "").lower()
    if eff == "off":
        # Qwen / DeepSeek / 火山 / 硅基流动等常用 enable_thinking；OpenAI 兼容推理模型用 reasoning_effort=none/minimal
        if any(k in m_low for k in ("qwen", "deepseek", "doubao", "glm", "hunyuan")):
            body["enable_thinking"] = False
            return True
        if re.match(r"^(?:o1|o3|o4|gpt-5)", m_low):
            body["reasoning_effort"] = "low"
            return True
        return False
    if eff in ("low", "medium", "high"):
        if any(k in m_low for k in ("qwen", "doubao", "glm")):
            body["enable_thinking"] = True
        body["reasoning_effort"] = eff
        return True
    return False


def _strip_thinking_fields(body: dict[str, Any]) -> bool:
    removed = False
    for k in ("reasoning_effort", "enable_thinking", "thinking"):
        if k in body:
            body.pop(k, None)
            removed = True
    return removed


def stream_external_llm(
    provider: dict[str, Any],
    model: str,
    messages: list[dict[str, Any]],
    system_prompt: str = "",
    temperature: float = 0.7,
    max_tokens: int = 4096,
    reasoning_effort: str = "auto",
    proxy_url: str | None = None,
    stop_event: threading.Event | None = None,
) -> Iterator[dict[str, str]]:
    """流式调用外部大模型，逐块产出 {"type": "delta"|"reasoning", "text": "..."}。"""
    protocol = (provider.get("protocol") or "openai").lower()
    base_url = _validate_provider_url(_normalize_base_url(provider.get("base_url") or "", protocol))
    api_key = (provider.get("api_key") or "").strip()
    supports_vision = bool(provider.get("supports_vision", True))
    proxies = _proxies_dict(proxy_url if provider.get("use_proxy") else None)
    timeout = max(20, int(provider.get("timeout") or 90))
    eff = (reasoning_effort or "auto").strip().lower()
    if eff not in ("auto", "off", "low", "medium", "high"):
        eff = "auto"

    if not model:
        raise RuntimeError("请先为当前外部 API 选择或填写模型名称")

    if protocol == "openai":
        headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        body: dict[str, Any] = {
            "model": model,
            "messages": _build_openai_messages(messages, system_prompt, supports_vision),
            "stream": True,
        }
        is_o_series = bool(re.match(r"^(?:o1|o3|o4|gpt-5)(?:[-_.]|$)", model, re.I))
        is_reasoner = is_o_series or bool(re.search(r"reasoner", model, re.I))
        if not is_reasoner:
            body["temperature"] = temperature
        if max_tokens:
            if is_o_series:
                body["max_completion_tokens"] = max_tokens
            else:
                body["max_tokens"] = max_tokens
        has_thinking_param = _apply_openai_thinking(body, model, eff)

        urls = _openai_url_candidates(base_url, "/chat/completions")
        last_err = ""
        for idx_u, url in enumerate(urls):
            retried_strip = False
            while True:
                with requests.post(url, headers=headers, json=body, stream=True, timeout=timeout, proxies=proxies, allow_redirects=False) as resp:
                    if resp.status_code >= 400:
                        err_body = resp.content[:600].decode("utf-8", errors="replace")
                        last_err = f"上游返回 HTTP {resp.status_code}: {err_body[:360]}"
                        # 若中转站不支持思考强度字段返回 400，自动剥离思考参数静默重试一次
                        if resp.status_code == 400 and has_thinking_param and not retried_strip:
                            if _strip_thinking_fields(body):
                                retried_strip = True
                                has_thinking_param = False
                                continue
                        if resp.status_code in (404, 405) and idx_u + 1 < len(urls):
                            break
                        raise RuntimeError(last_err)
                    ct = (resp.headers.get("content-type") or "").lower()
                    if "application/json" in ct and "event-stream" not in ct:
                        data = json.loads(resp.content.decode("utf-8", errors="replace"))
                        if isinstance(data, dict) and data.get("error"):
                            err = data["error"]
                            raise RuntimeError(f"模型返回错误: {err.get('message') if isinstance(err, dict) else err}")
                        msg = ((data.get("choices") or [{}])[0].get("message") or {})
                        rc = _extract_delta_text(msg.get("reasoning_content") or msg.get("reasoning"))
                        txt = _extract_delta_text(msg.get("content"))
                        t2, txt = _split_think_tags(txt)
                        if rc or t2:
                            yield {"type": "reasoning", "text": (rc + ("\n" if rc and t2 else "") + t2)}
                        if txt:
                            yield {"type": "delta", "text": txt}
                        return

                    in_think = False
                    think_buf = ""

                    def _flush_think_text(chunk_str: str, final: bool = False):
                        nonlocal in_think, think_buf
                        s = think_buf + chunk_str
                        think_buf = ""
                        out_events: list[dict[str, str]] = []
                        while s:
                            tag = "</think>" if in_think else "<think>"
                            idx = s.find(tag)
                            if idx >= 0:
                                head = s[:idx]
                                if head:
                                    out_events.append({"type": "reasoning" if in_think else "delta", "text": head})
                                in_think = not in_think
                                s = s[idx + len(tag):]
                                continue
                            # 若末尾可能是未闭合的 <think> / </think> 前缀，暂存至下一 chunk 合并判定
                            if not final:
                                keep = 0
                                max_k = min(len(tag) - 1, len(s))
                                for k in range(max_k, 0, -1):
                                    if tag.startswith(s[-k:]):
                                        keep = k
                                        break
                                if keep:
                                    emit = s[:-keep]
                                    if emit:
                                        out_events.append({"type": "reasoning" if in_think else "delta", "text": emit})
                                    think_buf = s[-keep:]
                                    break
                            out_events.append({"type": "reasoning" if in_think else "delta", "text": s})
                            break
                        return out_events

                    for raw_line in _iter_utf8_lines(resp):
                        if stop_event is not None and stop_event.is_set():
                            return
                        line = raw_line.strip()
                        if not line or not line.startswith("data:"):
                            continue
                        payload = line[5:].strip()
                        if payload == "[DONE]":
                            break
                        try:
                            obj = json.loads(payload)
                        except Exception:  # noqa: BLE001
                            continue
                        if isinstance(obj, dict) and obj.get("error"):
                            err = obj["error"]
                            msg_e = err.get("message") if isinstance(err, dict) else str(err)
                            raise RuntimeError(f"模型返回错误: {msg_e}")
                        choices = obj.get("choices") or []
                        if not choices:
                            continue
                        delta = choices[0].get("delta") or choices[0].get("message") or {}
                        rc = _extract_delta_text(delta.get("reasoning_content") or delta.get("reasoning"))
                        if rc:
                            yield {"type": "reasoning", "text": rc}
                        txt = _extract_delta_text(delta.get("content"))
                        if txt:
                            for ev in _flush_think_text(str(txt), final=False):
                                yield ev
                    if think_buf:
                        for ev in _flush_think_text("", final=True):
                            yield ev
                    return
        raise RuntimeError(last_err or "请求外部模型失败")

    if protocol == "anthropic":
        url = f"{base_url}/v1/messages"
        headers = {
            "Content-Type": "application/json",
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "Accept": "text/event-stream",
        }
        budget_map = {"low": 2048, "medium": 6144, "high": 12288}
        use_max = max_tokens or 4096
        body = {
            "model": model,
            "max_tokens": use_max,
            "stream": True,
            "messages": _build_anthropic_messages(messages, supports_vision),
        }
        has_thinking = False
        if eff in budget_map:
            b_tok = budget_map[eff]
            body["thinking"] = {"type": "enabled", "budget_tokens": b_tok}
            body["max_tokens"] = max(use_max, b_tok + 2048)
            has_thinking = True
        else:
            body["temperature"] = temperature
        if system_prompt:
            body["system"] = system_prompt
        retried = False
        while True:
            with requests.post(url, headers=headers, json=body, stream=True, timeout=timeout, proxies=proxies, allow_redirects=False) as resp:
                if resp.status_code >= 400:
                    err_body = resp.content[:600].decode("utf-8", errors="replace")
                    if resp.status_code == 400 and has_thinking and not retried:
                        body.pop("thinking", None)
                        body["temperature"] = temperature
                        has_thinking = False
                        retried = True
                        continue
                    raise RuntimeError(f"Anthropic 返回 HTTP {resp.status_code}: {err_body[:360]}")
                for raw_line in _iter_utf8_lines(resp):
                    if stop_event is not None and stop_event.is_set():
                        return
                    if not raw_line:
                        continue
                    line = raw_line.strip()
                    if not line.startswith("data:"):
                        continue
                    payload = line[5:].strip()
                    try:
                        obj = json.loads(payload)
                    except Exception:  # noqa: BLE001
                        continue
                    ev_type = obj.get("type")
                    if ev_type == "content_block_delta":
                        d = obj.get("delta") or {}
                        if d.get("type") == "thinking_delta" and d.get("thinking"):
                            yield {"type": "reasoning", "text": str(d["thinking"])}
                        elif d.get("type") == "text_delta" and d.get("text"):
                            yield {"type": "delta", "text": str(d["text"])}
                    elif ev_type == "error":
                        err = obj.get("error") or {}
                        raise RuntimeError(f"Anthropic 错误: {err.get('message') or err}")
                return

    if protocol == "gemini":
        safe_m = _safe_model_segment(model)
        url = f"{base_url}/v1beta/models/{safe_m}:streamGenerateContent"
        params = {"alt": "sse"}
        headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
        if api_key:
            headers["x-goog-api-key"] = api_key
        gen_cfg: dict[str, Any] = {"temperature": temperature, "maxOutputTokens": max_tokens or 4096}
        gem_budget = {"off": 0, "low": 2048, "medium": 8192, "high": 16384}
        has_thinking = False
        if eff in gem_budget:
            gen_cfg["thinkingConfig"] = {"thinkingBudget": gem_budget[eff]}
            has_thinking = True
        body = {
            "contents": _build_gemini_contents(messages, supports_vision),
            "generationConfig": gen_cfg,
        }
        if system_prompt:
            body["system_instruction"] = {"parts": [{"text": system_prompt}]}
        retried = False
        while True:
            with requests.post(url, headers=headers, params=params, json=body, stream=True, timeout=timeout, proxies=proxies, allow_redirects=False) as resp:
                if resp.status_code >= 400:
                    err_body = resp.content[:600].decode("utf-8", errors="replace")
                    if resp.status_code == 400 and has_thinking and not retried:
                        body["generationConfig"].pop("thinkingConfig", None)
                        has_thinking = False
                        retried = True
                        continue
                    raise RuntimeError(f"Gemini 返回 HTTP {resp.status_code}: {err_body[:360]}")
                for raw_line in _iter_utf8_lines(resp):
                    if stop_event is not None and stop_event.is_set():
                        return
                    if not raw_line:
                        continue
                    line = raw_line.strip()
                    if not line.startswith("data:"):
                        continue
                    payload = line[5:].strip()
                    try:
                        obj = json.loads(payload)
                    except Exception:  # noqa: BLE001
                        continue
                    cands = obj.get("candidates") or []
                    if not cands:
                        continue
                    parts = ((cands[0].get("content") or {}).get("parts") or [])
                    for part in parts:
                        txt = part.get("text") or ""
                        if not txt:
                            continue
                        if part.get("thought"):
                            yield {"type": "reasoning", "text": str(txt)}
                        else:
                            yield {"type": "delta", "text": str(txt)}
                return

    raise RuntimeError(f"不支持的协议: {protocol}")


def call_external_llm(
    provider: dict[str, Any],
    model: str,
    messages: list[dict[str, Any]],
    system_prompt: str = "",
    temperature: float = 0.65,
    max_tokens: int = 4096,
    reasoning_effort: str = "auto",
    proxy_url: str | None = None,
) -> tuple[str, str]:
    """同步聚合外部大模型调用，返回 (content, reasoning)。"""
    content_parts: list[str] = []
    reason_parts: list[str] = []
    for chunk in stream_external_llm(
        provider=provider,
        model=model,
        messages=messages,
        system_prompt=system_prompt,
        temperature=temperature,
        max_tokens=max_tokens,
        reasoning_effort=reasoning_effort,
        proxy_url=proxy_url,
    ):
        if chunk.get("type") == "reasoning":
            reason_parts.append(chunk.get("text") or "")
        else:
            content_parts.append(chunk.get("text") or "")
    content = "".join(content_parts).strip()
    reasoning = "".join(reason_parts).strip()
    t2, content = _split_think_tags(content)
    if t2:
        reasoning = (reasoning + ("\n\n" if reasoning else "") + t2).strip()
    return content, reasoning


def test_provider_connection(provider: dict[str, Any], model: str = "", proxy_url: str | None = None) -> dict[str, Any]:
    """快速测试外部 API 连通性与首响应耗时。"""
    use_model = (model or ((provider.get("models") or [""])[0])).strip()
    if not use_model:
        t0 = time.monotonic()
        models = fetch_provider_models(provider, proxy_url=proxy_url)
        ms = int((time.monotonic() - t0) * 1000)
        return {"ok": True, "latency_ms": ms, "models_found": len(models), "reply": f"已拉取 {len(models)} 个模型"}
    t0 = time.monotonic()
    text, _ = call_external_llm(
        provider=provider,
        model=use_model,
        messages=[{"role": "user", "content": "请仅回复 OK"}],
        system_prompt="简短回复测试请求。",
        temperature=0.0,
        max_tokens=32,
        proxy_url=proxy_url,
    )
    ms = int((time.monotonic() - t0) * 1000)
    return {"ok": True, "latency_ms": ms, "model": use_model, "reply": (text or "OK")[:80]}
