"""账号池与任务存储（JSON 落盘，原子写）。"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
import uuid

from browser_fingerprint import ensure_fingerprint, generate_fingerprint
from proxy import public_proxy

log = logging.getLogger("muse2api")
_LOCK = threading.RLock()
_MAX_FINISHED_TASKS = 500
_NULLABLE_ACCOUNT_FIELDS = frozenset({
    "ok", "expires_at", "first_login_at", "synced_at", "expiry_anchor",
    "last_keepalive", "logged_out_at",
})
_DAILY_SNAP_RE = re.compile(r"^accounts-\d{8}\.json$")


def _to_bool(v) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        return v.strip().lower() not in ("", "0", "false", "no", "off", "null", "none")
    return bool(v)

# 登录会话存在性检查；可用性仍须经上游认证（与 engine 一致）
# hatch_vml 是可选工作区令牌，缺失不能据此拒绝会话导入
ESSENTIAL_COOKIES = ("hatch_sess",)


def _is_pos(v) -> bool:
    try:
        return int(v) > 0
    except (TypeError, ValueError):
        return False


def _safe_int(v, default: int = 0) -> int:
    if v is None or isinstance(v, bool):
        return default
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


def _normalize_account_numbers(acc: dict):
    """对同步或加载进来的账号时间戳/计数字段做整数归一化，防止脏字符串导致比较抛 TypeError。"""
    if not isinstance(acc, dict):
        return
    for key in (
        "expires_at", "expiry_anchor", "synced_at", "last_keepalive",
        "checked_at", "updated_at", "created_at", "first_login_at", "logged_out_at",
    ):
        if key in acc and acc[key] is not None:
            v = _safe_int(acc[key], 0)
            acc[key] = v if v > 0 else None
    for key in ("cooldown_until", "fail_streak", "use_count"):
        if key in acc and acc[key] is not None:
            acc[key] = max(0, _safe_int(acc[key], 0))
    if isinstance(acc.get("cookies_exp"), dict):
        norm_ce = {}
        for k, v in acc["cookies_exp"].items():
            iv = _safe_int(v, 0)
            if iv > 0:
                norm_ce[k] = iv
        acc["cookies_exp"] = norm_ce


# hatch_vml 固定约 2 天，且不因使用而延长 —— 它就是决定账号寿命的那条 cookie。
# 实测对照：生成前后 synced_at 变了、也捞到新 cookie，但 4 条核心 cookie 的
# expires 一动不动。所以拿不到 hatch_vml 的 expires 时，按「导入时间 + 2 天」估算，
# 而不是退回到 hatch_native_auth_device 的 30 天（那个不决定生死，会误导用户）。
VML_TTL = 2 * 86400
WARMUP_SECONDS = 24 * 3600

DEFAULT_ANTIBAN_CONFIG: dict = {
    "browser_mutex": True,        # 可见独立 Chrome 窗口打开时，API 轮转自动跳过该账号
    "human_delay_min": 3.0,       # 同账号 API 请求最小随机冷却间隔（秒）
    "human_delay_max": 6.0,       # 同账号 API 请求最大随机冷却间隔（秒）
    "max_calls_per_hour": 30,     # 单号每小时 API 上限（0=不限）
    "cooldown_threshold": 2,      # 连续失败达到此次数自动熔断冷却
    "cooldown_minutes": 30,       # 熔断冷却时长（分钟）
    "skip_warmup_api": True,      # 登录不足 24h 的新号默认不进入自动 API 轮转
    "preflight_ip_check": True,   # 打开独立浏览器前自动检查同 IP 并发冲突
    "macos_notifications": True,  # 关键事件（出片完成/熔断冷却/会话临期）弹 macOS 原生通知
    "smart_quota_routing": True,  # 智能额度感知路由（优先消耗快重置的免费周额度）
    "sticky_session_ttl": 600,    # 会话亲和加速时长（秒，0=关闭，同一会话优先复用已唤醒账号）
    "keepalive_interval_min": 15, # 后台保活周期（分钟，0=仅手动，范围 0~120）
    "same_proxy_one_per_cycle": True, # 同代理防限流：每轮自动保活同代理最多放行 1 个账号
    "native_protocol_chat": True, # 对话优先走 Muse 原生 Noise 加密直连通道，失败自动回退浏览器
}

DEFAULT_ALERTS_CONFIG: dict = {
    "enabled": False,
    "bark_url": "",               # 例如 https://api.day.app/<你的Key>
    "telegram_bot_token": "",
    "telegram_chat_id": "",
    "webhook_url": "",            # 飞书 / 企微 / 钉钉 / 自定义 JSON Webhook
    "min_healthy_accounts": 2,    # 可用健康账号低于此阈值自动告警
    "daily_patrol_enabled": False,# 每日低频错峰巡检（自动更新会话与额度并推送日报）
    "daily_patrol_hour": 4,       # 每日巡检触发小时（0-23，按服务器本地时区）
    "patrol_interval_sec": 25,    # 巡检时每账号间隔秒数（低风控错峰）
    "last_patrol_date": "",
    "last_patrol_summary": "",
}

DEFAULT_AUTO_RELOGIN_CONFIG: dict = {
    "enabled": False,             # 默认关闭，在看板中开启后按保活周期自动对临期/失效号无头重登
    "lead_hours": 6,              # 距令牌到期不足多少小时触发自动续登（1~36）
    "on_auth_error": True,        # 账号认证失效（ok=False）时是否一并自动续登
    "cooldown_hours": 4,          # 单号续登失败后的退避冷却小时数（1~48）
    "max_consecutive_fails": 3,   # 连续失败上限，达到后暂停该号自动续登直至成功登录或人工重置
    "interval_sec": 30,           # 多号续登错峰间隔秒数（10~300）
    "max_per_cycle": 3,           # 单轮保活最多自动续登的账号数（1~20）
}


def auto_relogin_eligibility(acc: dict) -> tuple[bool, str]:
    """判定账号是否支持后台无人值守无头自动登录，返回 (是否支持, 策略标识)。"""
    if not isinstance(acc, dict):
        return False, "manual_only"
    email = (acc.get("email") or "").strip()
    if not email:
        return False, "manual_only"
    ltype = (acc.get("login_type") or "").strip().lower()
    has_pwd = bool((acc.get("password") or "").strip())
    has_totp = bool((acc.get("totp_secret") or "").strip())
    has_vurl = bool((acc.get("verify_url") or "").strip())
    if has_pwd and (ltype in ("password_2fa", "password") or has_totp or not has_vurl):
        return True, ("password_2fa" if has_totp else "password")
    if has_vurl:
        return True, "verify_url"
    if has_pwd:
        return True, "password"
    return False, "manual_only"


def _normalize_tags(raw) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, str):
        parts = [x.strip() for x in raw.replace("，", ",").split(",")]
    elif isinstance(raw, (list, tuple, set)):
        parts = [str(x).strip() for x in raw]
    else:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for p in parts:
        # 剔除可用于 HTML/JS 注入的引号与控制字符
        p = re.sub(r"[\'\"<>`\\;\r\n\t]", "", p).strip()
        if not p or len(p) > 24:
            continue
        k = p.lower()
        if k not in seen:
            seen.add(k)
            out.append(p)
    return out[:12]


def _quota_days_to_reset(reset_text: str) -> int:
    """解析类似 '12月9日' / 'Dec 9' 的周重置文本，返回距今天数（未知或已过期返回 99）。"""
    if not reset_text:
        return 99
    import datetime as _dt
    today = _dt.date.today()
    m = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*日?", str(reset_text))
    month, day = None, None
    if m:
        month, day = int(m.group(1)), int(m.group(2))
    else:
        months = {
            "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
            "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
        }
        m2 = re.search(r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+(\d{1,2})", str(reset_text), re.I)
        if m2:
            month, day = months[m2.group(1)[:3].lower()], int(m2.group(2))
    if not month or not day or not (1 <= month <= 12 and 1 <= day <= 31):
        return 99
    try:
        cand = _dt.date(today.year, month, day)
    except ValueError:
        return 99
    if cand < today:
        # 仅在跨年窗口（14 天内，例如 12 月底指向 1 月初）滚到下一年，已过期的旧缓存按未知(99)处理
        try:
            next_cand = _dt.date(today.year + 1, month, day)
        except ValueError:
            return 99
        next_days = (next_cand - today).days
        return next_days if 0 <= next_days <= 14 else 99
    return max(0, (cand - today).days)


def _has_positive_extra_quota(extra_text: str, extra_pct) -> bool:
    if extra_text:
        m = re.search(r"(\d+(?:\.\d+)?)\s*(?:亿|万)", extra_text)
        if m:
            try:
                if float(m.group(1)) > 0:
                    return True
            except ValueError:
                pass
    if extra_pct is not None:
        try:
            if float(extra_pct) < 98:
                return True
        except (TypeError, ValueError):
            pass
    return False


def _quota_routing_key(acc: dict) -> tuple:
    """生成智能额度路由排序键（越小越优先）：
    0: 周额度充足(<95%)，按 (距周重置越近, 周已用占比越低) 优先烧快重置的免费周额度；
    1: 暂无额度记录的正常号（均衡轮转）；
    2: 周额度已用尽但仍有额外额度；
    3: 明确已耗尽（周>=98%且无额外额度）。
    """
    q = acc.get("quota") if isinstance(acc.get("quota"), dict) else {}
    wp = q.get("weekly_used_pct")
    if wp is None:
        wp = q.get("used_pct")
    try:
        wp_num = float(wp) if wp is not None else None
    except (TypeError, ValueError):
        wp_num = None
    extra_text = str(
        q.get("extra_remaining")
        or q.get("extra_left")
        or q.get("extra_left_text")
        or q.get("extra_remaining_text")
        or q.get("extra_text")
        or ""
    )
    extra_pct = q.get("extra_used_pct")
    has_extra = _has_positive_extra_quota(extra_text, extra_pct)
    reset_days = _quota_days_to_reset(str(q.get("weekly_reset") or q.get("weekly_reset_text") or q.get("reset_text") or ""))
    last_used = float(acc.get("last_used") or 0.0)
    use_cnt = int(acc.get("use_count") or 0)
    if wp_num is not None:
        if wp_num < 95:
            # 把 10% 分桶，避免总盯着同一个号猛刷，在同档内按 last_used 轮转
            pct_bucket = int(wp_num // 15)
            return (0, min(reset_days, 14), pct_bucket, last_used, use_cnt)
        if has_extra:
            return (2, 99, 99, last_used, use_cnt)
        return (3, 99, 99, last_used, use_cnt)
    return (1, 99, 50, last_used, use_cnt)


def min_expiry(cookies_exp: dict | None) -> int | None:
    """核心 cookie 里最早过期的那个（通用兜底，不区分哪条决定寿命）。"""
    if not cookies_exp:
        return None
    vals = []
    for name in ESSENTIAL_COOKIES:
        v = cookies_exp.get(name)
        try:
            v = int(v)
        except (TypeError, ValueError):
            continue
        if v > 0:
            vals.append(v)
    if not vals:
        for v in cookies_exp.values():
            try:
                v = int(v)
            except (TypeError, ValueError):
                continue
            if v > 0:
                vals.append(v)
    return min(vals) if vals else None


def account_expiry(cookies_exp: dict | None,
                   base_ts: int | None = None) -> int | None:
    """账号实际失效时间。

    优先级：
      1) hatch_vml 的真实 expires（最准）；
      2) 拿不到就用 base_ts(导入/同步时刻) + VML_TTL 估算 —— 因为寿命就是 2 天；
      3) 都没有再退回核心 cookie 最早过期。
    """
    ce = cookies_exp or {}
    vml = ce.get("hatch_vml")
    if _is_pos(vml):
        return int(vml)
    if base_ts:
        return int(base_ts) + VML_TTL
    return min_expiry(ce)


def _read(path: str, default):
    if not os.path.isfile(path):
        return default
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return default


def _write(path: str, obj):
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d)
    try:
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


class Store:
    def __init__(self, cfg):
        self.cfg = cfg
        self._accounts_mtime: float = 0.0
        self._accounts_corrupt: bool = False
        self.accounts: list[dict] = []
        self._hourly_calls: dict[str, list[float]] = {}
        self._snap_count_cache: dict[str, tuple[float, int, int]] = {}
        self._subkey_dirty: bool = False
        self._subkey_last_flush: float = 0.0
        self._load_accounts_locked()
        raw_tasks = _read(cfg.tasks_file, {})
        self.tasks: dict[str, dict] = raw_tasks if isinstance(raw_tasks, dict) else {}
        raw_settings = _read(getattr(cfg, "settings_file", ""), {})
        self.settings: dict = raw_settings if isinstance(raw_settings, dict) else {}

    # ---------- 防封与风控策略 ----------
    def get_antiban_config(self) -> dict:
        raw = self.settings.get("antiban") if isinstance(self.settings.get("antiban"), dict) else {}
        cfg = dict(DEFAULT_ANTIBAN_CONFIG)
        cfg.update({k: v for k, v in raw.items() if k in DEFAULT_ANTIBAN_CONFIG})
        return cfg

    def set_antiban_config(self, updates: dict) -> dict:
        with _LOCK:
            cfg = self.get_antiban_config()
            for k in (
                "browser_mutex", "skip_warmup_api", "preflight_ip_check",
                "macos_notifications", "smart_quota_routing",
                "same_proxy_one_per_cycle", "native_protocol_chat",
            ):
                if k in updates and updates[k] is not None:
                    cfg[k] = _to_bool(updates[k])
            if "human_delay_min" in updates and updates["human_delay_min"] is not None:
                cfg["human_delay_min"] = max(0.0, min(60.0, float(updates["human_delay_min"])))
            if "human_delay_max" in updates and updates["human_delay_max"] is not None:
                cfg["human_delay_max"] = max(cfg["human_delay_min"], min(120.0, float(updates["human_delay_max"])))
            if "max_calls_per_hour" in updates and updates["max_calls_per_hour"] is not None:
                cfg["max_calls_per_hour"] = max(0, min(500, int(updates["max_calls_per_hour"])))
            if "cooldown_threshold" in updates and updates["cooldown_threshold"] is not None:
                cfg["cooldown_threshold"] = max(1, min(10, int(updates["cooldown_threshold"])))
            if "cooldown_minutes" in updates and updates["cooldown_minutes"] is not None:
                cfg["cooldown_minutes"] = max(1, min(720, int(updates["cooldown_minutes"])))
            if "sticky_session_ttl" in updates and updates["sticky_session_ttl"] is not None:
                cfg["sticky_session_ttl"] = max(0, min(3600, int(updates["sticky_session_ttl"])))
            if "keepalive_interval_min" in updates and updates["keepalive_interval_min"] is not None:
                cfg["keepalive_interval_min"] = max(0, min(120, int(updates["keepalive_interval_min"])))
            self.settings["antiban"] = cfg
            path = getattr(self.cfg, "settings_file", "")
            if path:
                _write(path, self.settings)
            return cfg

    # ---------- 全局前置中转代理（二级链式代理：前置 → 落地） ----------
    def get_front_proxy(self) -> dict:
        raw = self.settings.get("front_proxy")
        if not isinstance(raw, dict):
            return {"enabled": False, "server": "", "username": "", "password": ""}
        return {
            "enabled": bool(raw.get("enabled")),
            "server": str(raw.get("server") or ""),
            "username": str(raw.get("username") or ""),
            "password": str(raw.get("password") or ""),
        }

    def public_front_proxy(self) -> dict:
        fp = self.get_front_proxy()
        return {
            "enabled": bool(fp.get("enabled")),
            "server": fp.get("server") or "",
            "username": fp.get("username") or "",
            "has_password": bool(fp.get("password")),
        }

    def set_front_proxy(self, cfg: dict | None) -> dict:
        with _LOCK:
            if not cfg or not cfg.get("server"):
                cleaned = {"enabled": False, "server": "", "username": "", "password": ""}
            else:
                cleaned = {
                    "enabled": bool(cfg.get("enabled", True)),
                    "server": str(cfg["server"]),
                    "username": str(cfg.get("username") or ""),
                    "password": str(cfg.get("password") or ""),
                }
            self.settings["front_proxy"] = cleaned
            path = getattr(self.cfg, "settings_file", "")
            if path:
                _write(path, self.settings)
            return self.public_front_proxy()

    # ---------- 告警推送与每日错峰巡检配置 ----------
    def get_alerts_config(self) -> dict:
        raw = self.settings.get("alerts") if isinstance(self.settings.get("alerts"), dict) else {}
        cfg = dict(DEFAULT_ALERTS_CONFIG)
        cfg.update({k: v for k, v in raw.items() if k in DEFAULT_ALERTS_CONFIG})
        return cfg

    def set_alerts_config(self, updates: dict) -> dict:
        with _LOCK:
            cfg = self.get_alerts_config()
            for k in ("enabled", "daily_patrol_enabled"):
                if k in updates and updates[k] is not None:
                    cfg[k] = _to_bool(updates[k])
            for k in ("bark_url", "telegram_bot_token", "telegram_chat_id", "webhook_url", "last_patrol_date", "last_patrol_summary"):
                if k in updates and updates[k] is not None:
                    cfg[k] = str(updates[k]).strip()
            if "min_healthy_accounts" in updates and updates["min_healthy_accounts"] is not None:
                cfg["min_healthy_accounts"] = max(0, min(100, int(updates["min_healthy_accounts"])))
            if "daily_patrol_hour" in updates and updates["daily_patrol_hour"] is not None:
                cfg["daily_patrol_hour"] = max(0, min(23, int(updates["daily_patrol_hour"])))
            if "patrol_interval_sec" in updates and updates["patrol_interval_sec"] is not None:
                cfg["patrol_interval_sec"] = max(5, min(300, int(updates["patrol_interval_sec"])))
            self.settings["alerts"] = cfg
            path = getattr(self.cfg, "settings_file", "")
            if path:
                _write(path, self.settings)
            return cfg

    # ---------- 临期自动无头续登策略 ----------
    def get_auto_relogin_config(self) -> dict:
        raw = self.settings.get("auto_relogin") if isinstance(self.settings.get("auto_relogin"), dict) else {}
        cfg = dict(DEFAULT_AUTO_RELOGIN_CONFIG)
        cfg.update({k: v for k, v in raw.items() if k in DEFAULT_AUTO_RELOGIN_CONFIG})
        return cfg

    def set_auto_relogin_config(self, updates: dict) -> dict:
        with _LOCK:
            cfg = self.get_auto_relogin_config()
            for k in ("enabled", "on_auth_error"):
                if k in updates and updates[k] is not None:
                    cfg[k] = _to_bool(updates[k])
            if "lead_hours" in updates and updates["lead_hours"] is not None:
                cfg["lead_hours"] = max(1, min(36, int(updates["lead_hours"])))
            if "cooldown_hours" in updates and updates["cooldown_hours"] is not None:
                cfg["cooldown_hours"] = max(1, min(48, int(updates["cooldown_hours"])))
            if "max_consecutive_fails" in updates and updates["max_consecutive_fails"] is not None:
                cfg["max_consecutive_fails"] = max(1, min(10, int(updates["max_consecutive_fails"])))
            if "interval_sec" in updates and updates["interval_sec"] is not None:
                cfg["interval_sec"] = max(10, min(300, int(updates["interval_sec"])))
            if "max_per_cycle" in updates and updates["max_per_cycle"] is not None:
                cfg["max_per_cycle"] = max(1, min(20, int(updates["max_per_cycle"])))
            self.settings["auto_relogin"] = cfg
            path = getattr(self.cfg, "settings_file", "")
            if path:
                _write(path, self.settings)
            return cfg

    def record_auto_relogin_result(self, aid: str, ok: bool, message: str = "",
                                   cooldown_hours: int | None = None) -> dict | None:
        """记录账号最近一次自动无头续登结果，并维护失败退避与连续失败计数。"""
        cfg = self.get_auto_relogin_config()
        cd_h = int(cooldown_hours if cooldown_hours is not None else cfg.get("cooldown_hours", 4))
        now = int(time.time())
        with _LOCK:
            for a in self.accounts:
                if a["id"] == aid:
                    st = dict(a.get("auto_relogin") or {})
                    st["last_attempt_at"] = now
                    st["last_ok"] = bool(ok)
                    if ok:
                        st["last_success_at"] = now
                        st["last_error"] = ""
                        st["fail_count"] = 0
                        st["cooldown_until"] = 0
                    else:
                        st["last_error"] = str(message or "自动续登失败")[:240]
                        st["fail_count"] = int(st.get("fail_count") or 0) + 1
                        st["cooldown_until"] = now + max(1, cd_h) * 3600
                    a["auto_relogin"] = st
                    a["updated_at"] = now
                    self._save_accounts_locked()
                    return st
        return None

    def hourly_call_count(self, aid: str) -> int:
        with _LOCK:
            now = time.time()
            cutoff = now - 3600.0
            ts_list = self._hourly_calls.get(aid) or []
            fresh = [t for t in ts_list if t >= cutoff]
            if len(fresh) != len(ts_list):
                self._hourly_calls[aid] = fresh
            return len(fresh)

    def record_hourly_call(self, aid: str):
        with _LOCK:
            now = time.time()
            cutoff = now - 3600.0
            ts_list = [t for t in (self._hourly_calls.get(aid) or []) if t >= cutoff]
            ts_list.append(now)
            self._hourly_calls[aid] = ts_list

    def append_event(self, aid: str, kind: str, text: str):
        """在账号上追加一条简短关键操作/风控事件（最多保留最近 15 条）。"""
        with _LOCK:
            for a in self.accounts:
                if a["id"] == aid:
                    evs = list(a.get("events") or [])
                    evs.insert(0, {"ts": int(time.time()), "kind": kind, "text": str(text)[:180]})
                    a["events"] = evs[:15]
                    self._save_accounts_locked()
                    return

    def record_api_success(self, aid: str):
        with _LOCK:
            self.record_hourly_call(aid)
            now = int(time.time())
            for a in self.accounts:
                if a["id"] == aid:
                    dirty = False
                    if _safe_int(a.get("fail_streak"), 0) != 0:
                        a["fail_streak"] = 0
                        dirty = True
                    cd_until = _safe_int(a.get("cooldown_until"), 0)
                    if cd_until <= now:
                        if cd_until or a.get("cooldown_reason"):
                            a["cooldown_until"] = 0
                            a["cooldown_reason"] = ""
                            dirty = True
                    if dirty:
                        self._save_accounts_locked()
                    return

    def record_api_failure(self, aid: str, reason: str, force_cooldown: bool = False) -> bool:
        """记录单号失败次数，达到阈值或触发风控时自动进入冷却熔断。返回是否触发了熔断。"""
        cfg = self.get_antiban_config()
        threshold = int(cfg.get("cooldown_threshold") or 2)
        cd_sec = int(cfg.get("cooldown_minutes") or 30) * 60
        triggered = False
        with _LOCK:
            now = int(time.time())
            for a in self.accounts:
                if a["id"] == aid:
                    streak = int(a.get("fail_streak") or 0) + 1
                    a["fail_streak"] = streak
                    if force_cooldown or streak >= threshold:
                        a["cooldown_until"] = now + cd_sec
                        a["cooldown_reason"] = str(reason or "连续异常自动冷却")[:160]
                        evs = list(a.get("events") or [])
                        evs.insert(0, {
                            "ts": now,
                            "kind": "cooldown",
                            "text": f"触发自动熔断冷却 {cfg.get('cooldown_minutes', 30)} 分钟：{a['cooldown_reason']}",
                        })
                        a["events"] = evs[:15]
                        triggered = True
                    self._save_accounts_locked()
                    break
        return triggered

    def clear_cooldown(self, aid: str) -> bool:
        with _LOCK:
            for a in self.accounts:
                if a["id"] == aid:
                    a["cooldown_until"] = 0
                    a["cooldown_reason"] = ""
                    a["fail_streak"] = 0
                    evs = list(a.get("events") or [])
                    evs.insert(0, {"ts": int(time.time()), "kind": "info", "text": "已手动解除风控冷却"})
                    a["events"] = evs[:15]
                    self._save_accounts_locked()
                    return True
        return False

    def _file_mtime(self, path: str) -> float:
        try:
            return os.path.getmtime(path)
        except OSError:
            return 0.0

    def _quarantine_corrupt_accounts(self, path: str, reason: str):
        ts = time.strftime("%Y%m%d-%H%M%S")
        backup = f"{path}.corrupt-{ts}"
        try:
            shutil.copy2(path, backup)
            log.critical("accounts.json 损坏 (%s)，已备份至 %s；已阻止静默清空落盘！", reason, backup)
        except OSError as exc:
            log.critical("accounts.json 损坏 (%s)，备份失败 (%s)；已阻止静默清空落盘！", reason, exc)

    def _load_accounts_locked(self):
        path = self.cfg.accounts_file
        if not os.path.isfile(path):
            self.accounts = []
            self._accounts_corrupt = False
            self._accounts_mtime = 0.0
            return
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except Exception as exc:  # noqa: BLE001
            self._accounts_corrupt = True
            self._quarantine_corrupt_accounts(path, f"{type(exc).__name__}: {exc}")
            raise RuntimeError(f"账号库文件 {path} 解析失败，已保留现场并拒绝以空库覆盖") from exc
        if not isinstance(data, list):
            self._accounts_corrupt = True
            self._quarantine_corrupt_accounts(path, f"期望 list，实际 {type(data).__name__}")
            raise RuntimeError(f"账号库文件 {path} 结构异常（非数组），已保留现场并拒绝覆盖")
        valid_accounts = [a for a in data if isinstance(a, dict) and a.get("id")]
        self.accounts = valid_accounts
        self._accounts_corrupt = False
        for a in self.accounts:
            _normalize_account_numbers(a)
            ce = a.get("cookies_exp") or {}
            if a.get("cookies") and _is_pos(ce.get("hatch_vml")):
                a["expires_at"] = int(ce["hatch_vml"])
        self._accounts_mtime = self._file_mtime(path)

    def _save_accounts_locked(self):
        if getattr(self, "_accounts_corrupt", False):
            raise RuntimeError("账号库处于损坏只读保护状态，拒绝覆盖写入")
        _write(self.cfg.accounts_file, self.accounts)
        self._accounts_mtime = self._file_mtime(self.cfg.accounts_file)
        self._maybe_daily_snapshot_locked()

    # ---------- 每日自动滚动快照（保留最近 7 天，0600 权限） ----------
    def _snapshots_dir(self) -> str:
        return os.path.join(self.cfg.data_dir, "snapshots")

    def _maybe_daily_snapshot_locked(self):
        if not self.accounts:
            return
        try:
            sdir = self._snapshots_dir()
            os.makedirs(sdir, exist_ok=True)
            today_name = f"accounts-{time.strftime('%Y%m%d')}.json"
            today_path = os.path.join(sdir, today_name)
            if not os.path.isfile(today_path):
                _write(today_path, self.accounts)
                # 仅清理每日自动滚动快照 accounts-YYYYMMDD.json，绝不误删 manual-*.json 手动快照
                snaps = sorted(
                    f for f in os.listdir(sdir)
                    if _DAILY_SNAP_RE.match(f)
                )
                for old in snaps[:-7]:
                    try:
                        os.unlink(os.path.join(sdir, old))
                    except OSError:
                        pass
        except OSError:
            pass

    def create_manual_snapshot(self) -> dict:
        with _LOCK:
            self._reload_if_changed()
            sdir = self._snapshots_dir()
            os.makedirs(sdir, exist_ok=True)
            name = f"manual-{time.strftime('%Y%m%d-%H%M%S')}.json"
            path = os.path.join(sdir, name)
            _write(path, self.accounts)
            st = os.stat(path)
            return {"name": name, "count": len(self.accounts), "bytes": st.st_size, "mtime": int(st.st_mtime)}

    def list_snapshots(self) -> list[dict]:
        sdir = self._snapshots_dir()
        if not os.path.isdir(sdir):
            return []
        out = []
        for fn in sorted(os.listdir(sdir), reverse=True):
            if not ((fn.startswith("accounts-") or fn.startswith("manual-")) and fn.endswith(".json")):
                continue
            p = os.path.join(sdir, fn)
            if not os.path.isfile(p):
                continue
            try:
                st = os.stat(p)
                cached = self._snap_count_cache.get(fn)
                if cached and cached[0] == st.st_mtime and cached[1] == st.st_size:
                    cnt = cached[2]
                else:
                    data = _read(p, [])
                    cnt = len(data) if isinstance(data, list) else len((data or {}).get("accounts") or [])
                    if len(self._snap_count_cache) > 64:
                        self._snap_count_cache.clear()
                    self._snap_count_cache[fn] = (st.st_mtime, st.st_size, cnt)
                out.append({
                    "name": fn,
                    "manual": fn.startswith("manual-"),
                    "count": cnt,
                    "bytes": st.st_size,
                    "mtime": int(st.st_mtime),
                })
            except OSError:
                continue
        return out[:20]

    def restore_snapshot(self, name: str) -> dict:
        if not name or "/" in name or "\\" in name or ".." in name or not name.endswith(".json"):
            raise ValueError("非法的快照文件名")
        p = os.path.join(self._snapshots_dir(), name)
        if not os.path.isfile(p):
            raise FileNotFoundError("快照文件不存在")
        data = _read(p, None)
        accs = data if isinstance(data, list) else ((data or {}).get("accounts") if isinstance(data, dict) else None)
        if not isinstance(accs, list):
            raise ValueError("快照文件格式无效")
        return self.merge_sync_snapshot(accs, {})

    # ---------- 专用 API 子 Key 管理（仅限 /v1/* 调用，禁止访问 /admin/*） ----------
    @staticmethod
    def _hash_subkey(raw_key: str) -> str:
        return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()

    def _save_settings_locked(self):
        path = getattr(self.cfg, "settings_file", "")
        if path:
            _write(path, self.settings)

    def list_subkeys(self) -> list[dict]:
        with _LOCK:
            items = list(self.settings.get("api_subkeys") or [])
            return [
                {
                    "id": k.get("id"),
                    "name": k.get("name") or "未命名子 Key",
                    "prefix": k.get("prefix") or "m2a_sub_••••",
                    "created_at": k.get("created_at") or 0,
                    "last_used": k.get("last_used"),
                    "use_count": int(k.get("use_count") or 0),
                    "enabled": k.get("enabled", True) is not False,
                }
                for k in items
            ]

    def create_subkey(self, name: str = "") -> dict:
        with _LOCK:
            raw_key = "m2a_sub_" + secrets.token_hex(20)
            kid = "sk_" + uuid.uuid4().hex[:10]
            now = int(time.time())
            entry = {
                "id": kid,
                "name": (name or f"API 子 Key {time.strftime('%m-%d')}").strip()[:60],
                "prefix": raw_key[:14] + "••••" + raw_key[-4:],
                "key_hash": self._hash_subkey(raw_key),
                "created_at": now,
                "last_used": None,
                "use_count": 0,
                "enabled": True,
            }
            items = list(self.settings.get("api_subkeys") or [])
            items.insert(0, entry)
            self.settings["api_subkeys"] = items[:50]
            self._save_settings_locked()
            return {
                "id": kid,
                "name": entry["name"],
                "prefix": entry["prefix"],
                "api_key": raw_key,
                "created_at": now,
            }

    def delete_subkey(self, kid: str) -> bool:
        with _LOCK:
            items = list(self.settings.get("api_subkeys") or [])
            kept = [k for k in items if k.get("id") != kid]
            if len(kept) == len(items):
                return False
            self.settings["api_subkeys"] = kept
            self._save_settings_locked()
            return True

    def verify_subkey(self, token: str) -> dict | None:
        if not token or not token.startswith("m2a_sub_"):
            return None
        digest = self._hash_subkey(token)
        with _LOCK:
            items = self.settings.get("api_subkeys") or []
            for k in items:
                if k.get("enabled", True) is False:
                    continue
                if hmac.compare_digest(str(k.get("key_hash") or ""), digest):
                    now_ts = int(time.time())
                    k["last_used"] = now_ts
                    k["use_count"] = _safe_int(k.get("use_count"), 0) + 1
                    self._subkey_dirty = True
                    now_mono = time.monotonic()
                    if now_mono - self._subkey_last_flush >= 30.0:
                        self._save_settings_locked()
                        self._subkey_dirty = False
                        self._subkey_last_flush = now_mono
                    return k
        return None

    def flush_pending_settings(self):
        with _LOCK:
            if self._subkey_dirty:
                self._save_settings_locked()
                self._subkey_dirty = False
                self._subkey_last_flush = time.monotonic()

    def _reload_if_changed(self):
        """感知磁盘 accounts.json 变更并自动热重载，避免外部写入后界面看不到新数据。"""
        mtime = self._file_mtime(self.cfg.accounts_file)
        if mtime and mtime != self._accounts_mtime:
            with _LOCK:
                cur_mtime = self._file_mtime(self.cfg.accounts_file)
                if cur_mtime and cur_mtime != self._accounts_mtime:
                    self._load_accounts_locked()

    # ---------- 面板设置与账号锁定 ----------
    def get_setting(self, key: str, default=None):
        return self.settings.get(key, default)

    def set_setting(self, key: str, value):
        with _LOCK:
            self.settings[key] = value
            path = getattr(self.cfg, "settings_file", "")
            if path:
                _write(path, self.settings)
            return value

    def active_account_id(self) -> str | None:
        """手动锁定的当前账号；账号被删或禁用时自动回落为自动轮转。"""
        aid = self.settings.get("active_account_id")
        if not aid:
            return None
        acc = self.get_account(aid)
        if not acc or not acc.get("enabled", True):
            return None
        return aid

    def set_active_account(self, aid: str | None) -> str | None:
        """锁定 / 解除锁定当前账号（传 None 恢复自动轮转）。"""
        if aid is not None:
            acc = self.get_account(aid)
            if not acc:
                raise KeyError(aid)
            if not acc.get("enabled", True):
                raise ValueError("该账号已被禁用")
        self.set_setting("active_account_id", aid)
        return aid

    def account_profile_dir(self, aid: str) -> str:
        root = getattr(self.cfg, "chrome_profiles_dir", "") or os.path.join(self.cfg.data_dir, "chrome-profiles")
        return os.path.join(root, aid)

    # ---------- 账号 ----------
    def add_account(self, cookies: dict | None = None, label: str = "",
                    cookies_exp: dict | None = None,
                    remark: str = "", color: str = "",
                    account_id: str | None = None,
                    email: str = "", login_type: str = "",
                    password: str = "", totp_secret: str = "",
                    totp_url: str = "", verify_url: str = "",
                    region_hint: str = "", login_notes: str = "") -> dict:
        with _LOCK:
            self._reload_if_changed()
            aid = account_id or uuid.uuid4().hex[:12]
            norm_cookies = dict(cookies or {})
            exp = {k: int(v) for k, v in (cookies_exp or {}).items()
                   if _is_pos(v)}
            now = int(time.time())
            norm_email = (email or "").strip().lower()
            resolved_type = (login_type or "").strip() or (
                "cookie" if norm_cookies else ("password_2fa" if totp_secret else ("password" if password else "email_otp"))
            )
            acc = {"id": aid, "label": label or norm_email or aid, "cookies": norm_cookies,
                   "cookies_exp": exp,
                   "expires_at": (account_expiry(exp, now) if norm_cookies else None),
                   "expiry_anchor": None,
                   "enabled": True, "created_at": now, "updated_at": now,
                   "last_used": None, "last_keepalive": None, "use_count": 0,
                   "ok": None, "note": "", "remark": remark or "",
                   "color": color or "", "session_meta": {}, "synced_at": None,
                   "email": norm_email, "login_type": resolved_type,
                   "password": password or "", "totp_secret": totp_secret or "",
                   "totp_url": (totp_url or "").strip(),
                   "verify_url": (verify_url or "").strip(),
                   "region_hint": (region_hint or "").strip().upper(),
                   "login_notes": (login_notes or "").strip(),
                   "fingerprint": generate_fingerprint(aid, region_hint=(region_hint or "").strip().upper()),
                   "allow_api": True,
                   "first_login_at": (now if norm_cookies else None),
                   "cooldown_until": 0,
                   "cooldown_reason": "",
                   "fail_streak": 0,
                   "events": [{"ts": now, "kind": "info", "text": "账号入库建档"}],
                   "starred": False}
            self.accounts.append(acc)
            deleted = self.settings.get("deleted_accounts")
            if isinstance(deleted, dict):
                changed = False
                for key in (aid, f"email:{norm_email}" if norm_email else ""):
                    if key and key in deleted:
                        deleted.pop(key, None)
                        changed = True
                if changed and getattr(self.cfg, "settings_file", ""):
                    _write(self.cfg.settings_file, self.settings)
            self._save_accounts_locked()
            return acc

    @staticmethod
    def public_account(account: dict) -> dict:
        item = {
            k: v for k, v in account.items()
            if k not in ("cookies", "proxy", "password", "totp_secret")
        }
        item["proxy"] = public_proxy(account.get("proxy"))
        item["cookie_count"] = len(account.get("cookies", {}))
        item["pending"] = not bool(account.get("cookies"))
        item["email"] = account.get("email") or ""
        item["login_type"] = account.get("login_type") or ("cookie" if account.get("cookies") else "email_otp")
        item["verify_url"] = account.get("verify_url") or ""
        item["totp_url"] = account.get("totp_url") or ""
        item["region_hint"] = account.get("region_hint") or ""
        item["login_notes"] = account.get("login_notes") or ""
        item["has_password"] = bool(account.get("password"))
        item["has_totp"] = bool(account.get("totp_secret"))
        item["starred"] = bool(account.get("starred"))
        item["allow_api"] = account.get("allow_api", True) is not False
        now_ts = int(time.time())
        first_login = account.get("first_login_at") or (account.get("synced_at") if account.get("cookies") else None)
        warmup_left = max(0, (int(first_login) + WARMUP_SECONDS) - now_ts) if (account.get("cookies") and first_login) else 0
        item["first_login_at"] = first_login
        item["warmup_active"] = bool(warmup_left > 0)
        item["warmup_hours_left"] = round(warmup_left / 3600.0, 1) if warmup_left > 0 else 0
        cd_until = int(account.get("cooldown_until") or 0)
        item["cooldown_until"] = cd_until
        item["cooldown_active"] = bool(cd_until > now_ts)
        item["cooldown_minutes_left"] = max(0, int((cd_until - now_ts + 59) // 60)) if cd_until > now_ts else 0
        item["cooldown_reason"] = account.get("cooldown_reason") or ""
        item["fail_streak"] = int(account.get("fail_streak") or 0)
        item["events"] = list(account.get("events") or [])[:15]
        item["tags"] = _normalize_tags(account.get("tags"))
        has_cookies = bool(account.get("cookies"))
        ce = account.get("cookies_exp") or {}
        if has_cookies and _is_pos(ce.get("hatch_vml")):
            vml_ts = int(ce["hatch_vml"])
            item["expires_at"] = vml_ts
            item["vml_expires_at"] = vml_ts
            item["expiry_source"] = "measured"
            item["expires_estimated"] = False
        elif has_cookies:
            est_ts = account.get("expires_at") or account_expiry(
                ce, account.get("expiry_anchor") or account.get("created_at")
            )
            item["expires_at"] = int(est_ts) if _is_pos(est_ts) else None
            item["vml_expires_at"] = None
            item["expiry_source"] = "estimated" if item["expires_at"] else "unknown"
            item["expires_estimated"] = True
        else:
            item["expires_at"] = None
            item["vml_expires_at"] = None
            item["expiry_source"] = "unknown"
            item["expires_estimated"] = False
        item["session_expires_at"] = (
            int(ce["hatch_sess"]) if (has_cookies and _is_pos(ce.get("hatch_sess"))) else None
        )
        eligible, strategy = auto_relogin_eligibility(account)
        item["auto_relogin_eligible"] = eligible
        item["auto_relogin_strategy"] = strategy
        ar = account.get("auto_relogin") if isinstance(account.get("auto_relogin"), dict) else {}
        ar_cd = int(ar.get("cooldown_until") or 0)
        item["auto_relogin"] = {
            "last_attempt_at": ar.get("last_attempt_at"),
            "last_success_at": ar.get("last_success_at"),
            "last_ok": ar.get("last_ok"),
            "last_error": ar.get("last_error") or "",
            "fail_count": int(ar.get("fail_count") or 0),
            "cooldown_until": ar_cd,
            "in_cooldown": bool(ar_cd > now_ts),
        }
        fp = ensure_fingerprint(account)
        item["fingerprint"] = {
            "fp_id": fp.get("fp_id"),
            "region": fp.get("region"),
            "timezone": fp.get("timezone"),
            "locale": fp.get("locale"),
            "screen_width": fp.get("screen_width"),
            "screen_height": fp.get("screen_height"),
            "window_width": fp.get("window_width"),
            "window_height": fp.get("window_height"),
            "hardware_concurrency": fp.get("hardware_concurrency"),
            "device_memory": fp.get("device_memory"),
            "webgl_renderer": fp.get("webgl_renderer"),
            "webrtc_policy": fp.get("webrtc_policy") or "disable_non_proxied_udp",
            "created_at": fp.get("created_at"),
        }
        return item

    def list_accounts(self) -> list[dict]:
        with _LOCK:
            self._reload_if_changed()
            active_id = self.active_account_id()
            # 统计同代理与直连账号数（包含禁用账号，避免共用代理的禁用号被误报为独立IP）
            proxy_counts: dict[str, int] = {}
            for a in self.accounts:
                srv = ((a.get("proxy") or {}).get("server") or "").strip().lower()
                if srv:
                    proxy_counts[srv] = proxy_counts.get(srv, 0) + 1
            out = []
            for a in self.accounts:
                item = self.public_account(a)
                item["active"] = (a["id"] == active_id)
                pdir = self.account_profile_dir(a["id"])
                item["profile_exists"] = os.path.isdir(pdir)
                srv = ((a.get("proxy") or {}).get("server") or "").strip().lower()
                shared_cnt = proxy_counts.get(srv, 0) if srv else 0
                ps = a.get("proxy_status") or {}
                exit_country = (ps.get("exit_country") or "").strip().upper()
                hint_region = (a.get("region_hint") or "").strip().upper()
                region_mismatch = bool(exit_country and hint_region and exit_country != hint_region)
                if srv and shared_cnt <= 1 and not region_mismatch:
                    iso_level = "high"
                    iso_label = "强隔离 · 独立IP"
                elif region_mismatch:
                    iso_level = "warn"
                    iso_label = f"IP地区({exit_country})≠{hint_region}"
                elif srv and shared_cnt > 1:
                    iso_level = "warn"
                    iso_label = f"共用代理({shared_cnt}号)"
                else:
                    iso_level = "medium"
                    iso_label = "独立指纹 · 本机网络"
                item["isolation"] = {
                    "level": iso_level,
                    "label": iso_label,
                    "fp_id": item["fingerprint"]["fp_id"],
                    "profile_isolated": True,
                    "webrtc_protected": True,
                    "proxy_configured": bool(srv),
                    "proxy_shared_count": shared_cnt,
                    "exit_ip": ps.get("exit_ip"),
                    "exit_country": exit_country or None,
                    "region_mismatch": region_mismatch,
                }
                has_cookies = bool(a.get("cookies"))
                item["hourly_calls"] = self.hourly_call_count(a["id"])
                item["cookie_count"] = len(a.get("cookies", {}))
                item["essential_ok"] = (
                    all(a.get("cookies", {}).get(n) for n in ESSENTIAL_COOKIES)
                    if has_cookies else False
                )
                out.append(item)
            return out

    def ensure_account_fingerprint(self, aid: str) -> dict:
        """获取或补全并持久化该账号的独立浏览器指纹。"""
        with _LOCK:
            self._reload_if_changed()
            for a in self.accounts:
                if a["id"] == aid:
                    existing = a.get("fingerprint")
                    if isinstance(existing, dict) and existing.get("fp_id") and existing.get("user_agent"):
                        return existing
                    fp = generate_fingerprint(aid, region_hint=a.get("region_hint") or "")
                    a["fingerprint"] = fp
                    a["updated_at"] = int(time.time())
                    self._save_accounts_locked()
                    return fp
        raise KeyError(aid)

    def regenerate_fingerprint(self, aid: str, region_hint: str | None = None,
                               overrides: dict | None = None) -> dict:
        """为该账号重新生成一套全新独立指纹并落盘。"""
        with _LOCK:
            self._reload_if_changed()
            for a in self.accounts:
                if a["id"] == aid:
                    reg = (region_hint if region_hint is not None else a.get("region_hint") or "").strip().upper()
                    salt = uuid.uuid4().hex[:8]
                    fp = generate_fingerprint(aid, region_hint=reg, seed_salt=salt, overrides=overrides)
                    a["fingerprint"] = fp
                    if region_hint is not None:
                        a["region_hint"] = reg
                    a["updated_at"] = int(time.time())
                    self._save_accounts_locked()
                    return fp
        raise KeyError(aid)

    def delete_account(self, aid: str) -> bool:
        with _LOCK:
            self._reload_if_changed()
            target = next((a for a in self.accounts if a["id"] == aid), None)
            n = len(self.accounts)
            self.accounts = [a for a in self.accounts if a["id"] != aid]
            self._hourly_calls.pop(aid, None)
            self._save_accounts_locked()
            now = int(time.time())
            settings_dirty = False
            if target:
                deleted = self.settings.setdefault("deleted_accounts", {})
                deleted[aid] = now
                em = (target.get("email") or "").strip().lower()
                if em:
                    deleted[f"email:{em}"] = now
                if len(deleted) > 500:
                    sorted_items = sorted(deleted.items(), key=lambda kv: kv[1], reverse=True)[:500]
                    self.settings["deleted_accounts"] = dict(sorted_items)
                settings_dirty = True
            if self.settings.get("active_account_id") == aid:
                self.settings["active_account_id"] = None
                settings_dirty = True
            if settings_dirty:
                path = getattr(self.cfg, "settings_file", "")
                if path:
                    _write(path, self.settings)
            return len(self.accounts) != n

    def pick_account(self, preferred_id: str | None = None, rotate: bool = True,
                     force_rotate: bool = False, exclude_id: str | None = None,
                     exclude_ids: set[str] | list[str] | None = None,
                     record_use: bool = True, for_api: bool = True,
                     sticky_id: str | None = None) -> dict | None:
        """选择可用账号：自动遵守仅手工自用隔离(allow_api)、熔断冷却、小时配额、养号期、会话亲和与智能额度路由。"""
        with _LOCK:
            self._reload_if_changed()
            now_ts = int(time.time())
            ab = self.get_antiban_config()
            max_hr = int(ab.get("max_calls_per_hour") or 0)
            skip_warmup = bool(ab.get("skip_warmup_api", True))
            smart_quota = bool(ab.get("smart_quota_routing", True))

            live = [a for a in self.accounts if a.get("enabled", True) and a.get("cookies")]
            if for_api:
                # 严格遵守「仅手工自用」开关与熔断冷却期
                live = [
                    a for a in live
                    if a.get("allow_api", True) is not False
                    and int(a.get("cooldown_until") or 0) <= now_ts
                ]
            if not live:
                return None

            blocked = set(exclude_ids or [])
            if exclude_id:
                blocked.add(exclude_id)
            if blocked:
                available = [a for a in live if a["id"] not in blocked]
                if available:
                    live = available
                elif exclude_ids is not None:
                    return None
                elif len(live) > 1:
                    live = [a for a in live if a["id"] != exclude_id] or live

            if for_api and max_hr > 0:
                under_cap = [a for a in live if self.hourly_call_count(a["id"]) < max_hr]
                if under_cap:
                    live = under_cap

            if preferred_id and not rotate and not force_rotate:
                for a in live:
                    if a["id"] == preferred_id and a.get("ok") is not False:
                        self._sticky_id = preferred_id
                        self._sticky_count = 1
                        if record_use:
                            a["last_used"] = time.time()
                            a["use_count"] = a.get("use_count", 0) + 1
                            self._save_accounts_locked()
                        return a

            # 会话亲和加速（Sticky Session）：同会话短时间内优先复用已唤醒 VM 的健康账号
            if sticky_id and not force_rotate:
                for a in live:
                    if a["id"] == sticky_id and a.get("ok") is not False:
                        q_rank = _quota_routing_key(a)[0] if smart_quota else 0
                        if q_rank < 3:  # 未明确耗尽时直接复用
                            self._sticky_id = sticky_id
                            self._sticky_count = 1
                            if record_use:
                                a["last_used"] = time.time()
                                a["use_count"] = a.get("use_count", 0) + 1
                                self._save_accounts_locked()
                            return a

            if for_api and skip_warmup:
                matured = [
                    a for a in live
                    if not ((a.get("first_login_at") or a.get("synced_at") or 0)
                            and (now_ts - int(a.get("first_login_at") or a.get("synced_at") or 0)) < WARMUP_SECONDS)
                ]
                # 仅当池里还有已过养号期的账号时才优先跳过新号，避免池里只有新号时完全不可用
                if matured:
                    live = matured

            healthy = [a for a in live if a.get("ok") is not False]
            candidates = healthy if healthy else live
            if for_api and smart_quota:
                candidates.sort(key=_quota_routing_key)
            else:
                candidates.sort(key=lambda a: (a.get("last_used") or 0.0, a.get("use_count") or 0))
            acc = candidates[0]
            self._sticky_id = acc["id"]
            self._sticky_count = 1
            if record_use:
                acc["last_used"] = time.time()
                acc["use_count"] = acc.get("use_count", 0) + 1
                self._save_accounts_locked()
            return acc

    def accounts_snapshot(self) -> list[dict]:
        """线程安全地返回当前账号列表浅拷贝，避免并发迭代期间被原地修改。"""
        with _LOCK:
            self._reload_if_changed()
            return [dict(a) for a in self.accounts]

    def record_account_use(self, aid: str):
        """在确认拿到账号并发租约后再记账 last_used / use_count，避免未拿到租约时污染计数。"""
        with _LOCK:
            self._reload_if_changed()
            for a in self.accounts:
                if a["id"] == aid:
                    a["last_used"] = time.time()
                    a["use_count"] = _safe_int(a.get("use_count"), 0) + 1
                    self._save_accounts_locked()
                    return

    def touch_keepalive(self, aid: str, ok: bool | None = True, note: str = ""):
        """ok=None 仅记录未确认的检测；保留上次账号状态、成功保活时间和有效期。"""
        with _LOCK:
            self._reload_if_changed()
            now_ts = int(time.time())
            for a in self.accounts:
                if a["id"] == aid:
                    if ok is not None:
                        a["ok"] = ok
                    if ok is True:
                        a["last_keepalive"] = now_ts
                        # ponytail: 只信实际 Cookie 到期时间或原导入锚点，不凭检测成功虚推 48h。
                        a["expires_at"] = account_expiry(
                            a.get("cookies_exp"), a.get("expiry_anchor") or a.get("created_at"))
                    if note:
                        a["note"] = note[:300]
                    a["checked_at"] = now_ts
                    self._save_accounts_locked()
                    return

    def mark(self, aid: str, ok: bool, note: str = ""):
        with _LOCK:
            self._reload_if_changed()
            for a in self.accounts:
                if a["id"] == aid:
                    a["ok"] = ok
                    a["note"] = note[:300]
                    a["checked_at"] = int(time.time())
                    self._save_accounts_locked()
                    return

    def get_account(self, aid: str) -> dict | None:
        with _LOCK:
            self._reload_if_changed()
            for a in self.accounts:
                if a["id"] == aid:
                    return a
            return None

    def get_account_by_email(self, email: str) -> dict | None:
        with _LOCK:
            self._reload_if_changed()
            target = (email or "").strip().lower()
            if not target:
                return None
            for a in self.accounts:
                if (a.get("email") or "").strip().lower() == target:
                    return a
            return None

    def merge_quota(
        self,
        aid: str,
        patch: dict,
        *,
        source: str = "http_action",
        protect_fresh_sec: int = 0,
        require_cookies: bool = False,
    ) -> tuple[bool, dict | None]:
        """原子合并账号额度（统一规范字段 + 防陈旧被动上报倒退覆盖 + 防并发丢更新）。"""
        now_ts = int(time.time())
        with _LOCK:
            acc = next((a for a in self.accounts if a.get("id") == aid), None)
            if not acc:
                return False, None
            if require_cookies and not acc.get("cookies"):
                return False, dict(acc.get("quota") or {})
            q_old = dict(acc.get("quota") or {})
            old_checked = int(q_old.get("checked_at") or 0)
            old_source = str(q_old.get("source") or "")
            old_pct = q_old.get("weekly_used_pct")

            # 防陈旧被动 DOM 覆盖刚通过精准 http_action/cdp 查到的更新值
            if (
                source == "passive_dom"
                and protect_fresh_sec > 0
                and old_source in ("http_action", "cdp", "browser")
                and old_checked > 0
                and (now_ts - old_checked) < protect_fresh_sec
                and old_pct is not None
                and patch.get("weekly_used_pct") is not None
            ):
                new_reset = str(patch.get("weekly_reset") or "").strip()
                old_reset = str(q_old.get("weekly_reset") or "").strip()
                same_cycle = (not new_reset) or (not old_reset) or (new_reset == old_reset)
                if same_cycle and float(patch["weekly_used_pct"]) < float(old_pct):
                    return False, q_old

            merged = dict(q_old)
            changed = False
            for k, v in patch.items():
                if v is None or v == "":
                    continue
                if merged.get(k) != v:
                    changed = True
                merged[k] = v
            if merged.get("weekly_used_pct") is None:
                return False, q_old
            if not changed and q_old.get("found"):
                return False, q_old

            merged["found"] = True
            merged["source"] = source
            merged["checked_at"] = max(now_ts, old_checked)
            # 重建一致的 raw 摘要，避免保留过期的旧 raw/quota_status
            raw_parts = []
            if merged.get("plan"):
                raw_parts.append(str(merged["plan"]))
            if merged.get("weekly_used_pct") is not None:
                raw_parts.append(f"{merged['weekly_used_pct']}% used")
            if merged.get("weekly_reset"):
                raw_parts.append(f"resets {merged['weekly_reset']}")
            extra_lbl = merged.get("extra_remaining") or merged.get("extra_left")
            if extra_lbl:
                raw_parts.append(str(extra_lbl))
            if raw_parts:
                merged["raw"] = " | ".join(raw_parts)
            acc["quota"] = merged
            self._save_accounts_locked()
            return True, dict(merged)

    def update_account(self, aid: str, **kw) -> dict | None:
        """更新标签 / 启用状态 / cookies / 有效期等；值为 None 的字段跳过。

        传了 cookies_exp 会自动重算 expires_at，不用调用方自己算。
        估算锚点 expiry_anchor 的维护规则（避免有效期被反复虚推）：
          - 读到了 hatch_vml 的真实 expires  -> 清空锚点，直接用真值；
          - 读不到且锚点为空                -> 把锚点钉在当下（只钉一次）；
          - 补入全新会话 cookie（重登）      -> 调用方显式传 expiry_anchor=now 重置。
        """
        with _LOCK:
            for a in self.accounts:
                if a["id"] == aid:
                    for k, v in kw.items():
                        if v is not None or k in _NULLABLE_ACCOUNT_FIELDS:
                            if k == "email" and isinstance(v, str):
                                a[k] = v.strip().lower()
                            elif k == "region_hint" and isinstance(v, str):
                                a[k] = v.strip().upper()
                            elif k == "tags":
                                a[k] = _normalize_tags(v)
                            else:
                                a[k] = v
                    if "cookies_exp" in kw and kw["cookies_exp"] is not None:
                        ce = a["cookies_exp"]
                        if _is_pos(ce.get("hatch_vml")):
                            a["expiry_anchor"] = None
                        elif not a.get("expiry_anchor"):
                            a["expiry_anchor"] = int(time.time())
                        a["expires_at"] = account_expiry(
                            ce, a.get("expiry_anchor") or a.get("created_at"))
                    elif "cookies" in kw and a.get("cookies") and not a.get("expires_at"):
                        anchor = a.get("expiry_anchor") or int(time.time())
                        a["expiry_anchor"] = anchor
                        a["expires_at"] = account_expiry(a.get("cookies_exp"), anchor)
                    if "cookies" in kw and a.get("cookies") and not a.get("first_login_at"):
                        a["first_login_at"] = int(time.time())
                    if "cookies" in kw and isinstance(kw["cookies"], dict) and kw["cookies"].get("hatch_sess"):
                        a["logged_out_at"] = None
                        ar = a.get("auto_relogin")
                        if isinstance(ar, dict) and (ar.get("fail_count") or ar.get("cooldown_until")):
                            ar = dict(ar)
                            ar["fail_count"] = 0
                            ar["cooldown_until"] = 0
                            a["auto_relogin"] = ar
                    a["updated_at"] = int(time.time())
                    self._save_accounts_locked()
                    return a
        return None

    def logout_account(self, aid: str, note: str = "") -> dict | None:
        """一键退出已登录账号并转为待登录状态（保留邮箱/密码/2FA/接码链接/指纹/代理/标签/备注）。"""
        with _LOCK:
            self._reload_if_changed()
            now_ts = int(time.time())
            for a in self.accounts:
                if a["id"] == aid:
                    a["cookies"] = {}
                    a["cookies_exp"] = {}
                    a["expires_at"] = None
                    a["expiry_anchor"] = None
                    a["synced_at"] = None
                    a["last_keepalive"] = None
                    a["first_login_at"] = None
                    a["ok"] = None
                    a["session_meta"] = {}
                    a["logged_out_at"] = now_ts
                    a["note"] = (note or "已手动退出登录，转为待登录")[:300]
                    a["updated_at"] = now_ts
                    evs = list(a.get("events") or [])
                    evs.insert(0, {"ts": now_ts, "kind": "logout", "text": "已一键退出登录，转为待登录（保留凭据/指纹/代理）"})
                    a["events"] = evs[:15]
                    if self.settings.get("active_account_id") == aid:
                        self.settings["active_account_id"] = None
                        self._save_settings_locked()
                    self._save_accounts_locked()
                    return a
        return None

    # ---------- 多端双向同步 ----------
    @staticmethod
    def _cookie_freshness(acc: dict) -> int:
        if not acc.get("cookies"):
            return 0
        return max(
            int(acc.get("synced_at") or 0),
            int(acc.get("last_keepalive") or 0),
            int(acc.get("expiry_anchor") or 0),
            int(acc.get("checked_at") or 0),
            int(acc.get("updated_at") or 0),
            int(acc.get("created_at") or 0),
            1,
        )

    @staticmethod
    def _account_updated_ts(acc: dict) -> int:
        return max(
            int(acc.get("updated_at") or 0),
            int(acc.get("checked_at") or 0),
            int(acc.get("synced_at") or 0),
            int(acc.get("created_at") or 0),
        )

    def export_sync_snapshot(self) -> dict:
        with _LOCK:
            self._reload_if_changed()
            return {
                "version": 2,
                "exported_at": int(time.time()),
                "accounts": json.loads(json.dumps(self.accounts, ensure_ascii=False)),
                "deleted": dict(self.settings.get("deleted_accounts") or {}),
            }

    def merge_sync_snapshot(self, remote_accounts: list[dict],
                            remote_deleted: dict | None = None,
                            include_proxy: bool = False) -> dict:
        """按 id / email / hatch_sess 与 updated_at 双向合并远程快照（quota 按 checked_at 独立取最新，幂等不虚推时间戳）。

        include_proxy=False（默认）时保留本机代理配置，避免 Mac/VPS 跨端同步时互相覆盖本地代理。
        """
        meta_keys = (
            "label", "remark", "color", "enabled", "starred", "allow_api", "first_login_at", "tags",
            "email", "login_type", "password", "totp_secret", "totp_url", "verify_url",
            "region_hint", "login_notes", "fingerprint", "invite",
            "cooldown_until", "cooldown_reason", "fail_streak", "events",
        ) + (("proxy", "proxy_status") if include_proxy else ())

        def _quota_ts(acc: dict) -> int:
            q = acc.get("quota")
            if not isinstance(q, dict) or not q:
                return 0
            return max(
                int(q.get("checked_at") or 0),
                int(q.get("updated_at") or 0),
                1 if any(q.get(f) is not None for f in ("weekly_used_pct", "used_pct", "extra_remaining", "plan")) else 0,
            )
        with _LOCK:
            self._load_accounts_locked() if (self._file_mtime(self.cfg.accounts_file) and self._file_mtime(self.cfg.accounts_file) != self._accounts_mtime) else None
            local_deleted = dict(self.settings.get("deleted_accounts") or {})
            merged_deleted = dict(local_deleted)
            for k, ts in (remote_deleted or {}).items():
                try:
                    ts_int = int(ts)
                except (TypeError, ValueError):
                    continue
                if ts_int > int(merged_deleted.get(k) or 0):
                    merged_deleted[k] = ts_int

            def _deleted_ts(acc: dict) -> int:
                aid = acc.get("id") or ""
                em = (acc.get("email") or "").strip().lower()
                return max(
                    int(merged_deleted.get(aid) or 0),
                    int(merged_deleted.get(f"email:{em}") or 0) if em else 0,
                )

            def _find_match(r_acc: dict) -> dict | None:
                rid = r_acc.get("id")
                rem = (r_acc.get("email") or "").strip().lower()
                rsess = (r_acc.get("cookies") or {}).get("hatch_sess")
                for a in self.accounts:
                    if rid and a.get("id") == rid:
                        return a
                if rem:
                    for a in self.accounts:
                        if (a.get("email") or "").strip().lower() == rem:
                            return a
                if rsess:
                    for a in self.accounts:
                        if (a.get("cookies") or {}).get("hatch_sess") == rsess:
                            return a
                return None

            added_count = 0
            updated_count = 0
            deleted_count = 0

            # 先处理本地账号被远程删除的情况
            kept: list[dict] = []
            for a in self.accounts:
                dts = _deleted_ts(a)
                if dts and dts > self._account_updated_ts(a):
                    deleted_count += 1
                    if self.settings.get("active_account_id") == a["id"]:
                        self.settings["active_account_id"] = None
                    continue
                kept.append(a)
            self.accounts = kept

            for raw in (remote_accounts or []):
                if not isinstance(raw, dict):
                    continue
                r_acc = json.loads(json.dumps(raw, ensure_ascii=False))
                r_ts = self._account_updated_ts(r_acc)
                if _deleted_ts(r_acc) > r_ts:
                    continue

                local = _find_match(r_acc)
                if local is None:
                    if not r_acc.get("id"):
                        r_acc["id"] = uuid.uuid4().hex[:12]
                    if not include_proxy:
                        r_acc.pop("proxy", None)
                        r_acc.pop("proxy_status", None)
                    r_acc.setdefault("cookies", {})
                    r_acc.setdefault("cookies_exp", {})
                    r_acc["updated_at"] = r_ts or int(time.time())
                    _normalize_account_numbers(r_acc)
                    self.accounts.append(r_acc)
                    added_count += 1
                    continue

                l_ts = self._account_updated_ts(local)
                changed = False
                if r_ts > l_ts:
                    for k in meta_keys:
                        if k in r_acc:
                            val = r_acc[k]
                            # 避免远程空密码/空密钥/空指纹意外抹掉本地已有凭据与防封隔离字段
                            if k in ("password", "totp_secret", "verify_url", "email", "fingerprint") and not val and local.get(k):
                                continue
                            if k == "tags":
                                val = _normalize_tags(val)
                            if local.get(k) != val:
                                local[k] = val
                                changed = True
                    local["updated_at"] = r_ts

                # quota 单独按 checked_at 比较，避免远端改备注时用旧/空额度把最新额度覆盖掉
                if _quota_ts(r_acc) > _quota_ts(local):
                    local["quota"] = r_acc["quota"]
                    changed = True

                l_fresh = self._cookie_freshness(local)
                r_fresh = self._cookie_freshness(r_acc)
                l_out = _safe_int(local.get("logged_out_at"), 0)
                r_out = _safe_int(r_acc.get("logged_out_at"), 0)

                # 若远端执行了比本地会话更新的「退出登录」，同步清空本地会话防止旧 Cookie 复活
                if r_out > l_out and r_out >= l_fresh and r_out >= r_fresh:
                    local["cookies"] = {}
                    local["cookies_exp"] = {}
                    local["expires_at"] = None
                    local["expiry_anchor"] = None
                    local["synced_at"] = None
                    local["last_keepalive"] = None
                    local["first_login_at"] = None
                    local["ok"] = None
                    local["session_meta"] = {}
                    local["logged_out_at"] = r_out
                    if r_acc.get("note"):
                        local["note"] = r_acc["note"]
                    if self.settings.get("active_account_id") == local.get("id"):
                        self.settings["active_account_id"] = None
                        self._save_settings_locked()
                    changed = True
                elif r_fresh > l_fresh and r_fresh > max(l_out, r_out):
                    for ck in ("cookies", "cookies_exp", "expires_at", "expiry_anchor",
                               "synced_at", "last_keepalive", "checked_at", "session_meta",
                               "ok", "note"):
                        if ck in r_acc:
                            local[ck] = r_acc[ck]
                    local["logged_out_at"] = None
                    changed = True

                if changed:
                    _normalize_account_numbers(local)
                    local["updated_at"] = max(l_ts, r_ts)
                    updated_count += 1

            if len(merged_deleted) > 500:
                merged_deleted = dict(sorted(merged_deleted.items(), key=lambda kv: _safe_int(kv[1], 0))[-500:])
            if merged_deleted != local_deleted:
                self.settings["deleted_accounts"] = merged_deleted
                path = getattr(self.cfg, "settings_file", "")
                if path:
                    _write(path, self.settings)
            if added_count or updated_count or deleted_count:
                self._save_accounts_locked()
            return {
                "added": added_count,
                "updated": updated_count,
                "deleted": deleted_count,
                "total": len(self.accounts),
            }

    def stats(self) -> dict:
        with _LOCK:
            self._reload_if_changed()
            now = int(time.time())
            total = len(self.accounts)
            enabled = sum(1 for a in self.accounts if a.get("enabled", True))
            pending = sum(1 for a in self.accounts if not a.get("cookies"))
            bad = sum(1 for a in self.accounts
                      if a.get("enabled", True) and a.get("cookies") and a.get("ok") is False)
            healthy = sum(1 for a in self.accounts
                          if a.get("enabled", True) and a.get("cookies") and a.get("ok") is True)
            expiring = 0
            expired = 0
            for a in self.accounts:
                if not (a.get("enabled", True) and a.get("cookies")):
                    continue
                exp_ts = _safe_int(a.get("expires_at"), 0)
                if exp_ts <= 0:
                    continue
                if exp_ts <= now:
                    expired += 1
                elif exp_ts - now < 3 * 86400:
                    expiring += 1
            return {"total": total, "enabled": enabled, "disabled": total - enabled,
                    "pending": pending, "healthy": healthy, "error": bad,
                    "expiring": expiring, "expired": expired}

    # ---------- 任务 ----------
    def create_task(self, kind: str, prompt: str) -> dict:
        with _LOCK:
            tid = "task_" + uuid.uuid4().hex[:20]
            t = {"id": tid, "object": "task", "kind": kind, "prompt": prompt,
                 "status": "queued", "created_at": int(time.time()),
                 "updated_at": int(time.time()), "result": None, "error": None}
            self.tasks[tid] = t
            # 限制已结束任务数量上限，防止 tasks.json 无限膨胀
            finished = [
                (k, v.get("created_at") or 0)
                for k, v in self.tasks.items()
                if (v.get("status") or "").lower() not in ("queued", "processing")
            ]
            if len(finished) > _MAX_FINISHED_TASKS:
                finished.sort(key=lambda item: item[1], reverse=True)
                for drop_id, _ in finished[_MAX_FINISHED_TASKS:]:
                    self.tasks.pop(drop_id, None)
            _write(self.cfg.tasks_file, self.tasks)
            return t

    def update_task(self, tid: str, **kw):
        with _LOCK:
            t = self.tasks.get(tid)
            if not t:
                return None
            t.update(kw)
            t["updated_at"] = int(time.time())
            _write(self.cfg.tasks_file, self.tasks)
            return t

    def get_task(self, tid: str) -> dict | None:
        with _LOCK:
            return self.tasks.get(tid)

    def tasks_snapshot(self) -> list[dict]:
        with _LOCK:
            return list(self.tasks.values())

    def list_tasks(self, limit: int = 50) -> list[dict]:
        with _LOCK:
            items = sorted(self.tasks.values(),
                           key=lambda t: t.get("created_at") or 0, reverse=True)
            return items[:limit]

    def delete_task(self, tid: str) -> bool:
        with _LOCK:
            if tid in self.tasks:
                del self.tasks[tid]
                _write(self.cfg.tasks_file, self.tasks)
                return True
            return False

    def clear_tasks(self, keep: int = 0, scope: str = "finished") -> int:
        """安全清理任务：finished=仅清理已结束任务（默认，保护进行中任务），failed=仅清理失败/中断，all=清理全部。"""
        with _LOCK:
            items = sorted(self.tasks.values(),
                           key=lambda t: t.get("created_at") or 0, reverse=True)
            keep_ids = {t["id"] for t in items[:max(0, keep)]}
            kept: dict[str, dict] = {}
            removed = 0
            for tid, t in self.tasks.items():
                st = (t.get("status") or "").lower()
                is_active = st in ("queued", "processing")
                should_delete = False
                if tid in keep_ids:
                    should_delete = False
                elif scope == "all":
                    should_delete = True
                elif scope == "failed":
                    should_delete = st in ("failed", "interrupted")
                else:
                    should_delete = not is_active
                if should_delete:
                    removed += 1
                else:
                    kept[tid] = t
            self.tasks = kept
            _write(self.cfg.tasks_file, self.tasks)
            return removed
