"""Muse Hub API 与管理后台的 Pydantic 请求模型定义（集中管理，便于查阅与扩展）。"""
from __future__ import annotations

from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel, Field, SecretStr, field_validator, model_validator

from proxy import normalize_server, split_proxy_url


class ImageRequest(BaseModel):
    prompt: str
    model: str = "muse-image"
    n: int = 1
    size: str | None = None
    aspect_ratio: str | None = None
    response_format: str = "url"      # url | b64_json
    timeout: int | None = Field(default=None, ge=1, le=600)
    extra: str | None = None
    image: Any = None
    images: list | None = None
    videos: list | None = None
    audios: list | None = None
    files: list | None = None
    reference_image: str | None = None
    parent_task_id: str | None = None
    parent_media: str | None = None
    thread_id: str | None = None
    muse_thread_url: str | None = None
    account_id: str | None = None
    async_: bool = Field(False, alias="async")


class VideoRequest(BaseModel):
    prompt: str
    model: str = "muse-video"
    duration: int | None = None
    size: str | None = None
    aspect_ratio: str | None = None
    resolution: str | None = None
    timeout: int | None = Field(default=None, ge=1, le=1800)
    extra: str | None = None
    image: Any = None
    images: list | None = None
    videos: list | None = None
    audios: list | None = None
    files: list | None = None
    image_url: Any = None
    reference_image: str | None = None
    parent_task_id: str | None = None
    parent_media: str | None = None
    thread_id: str | None = None
    muse_thread_url: str | None = None
    account_id: str | None = None
    edit_mode: str = "auto"           # auto | video_edit | extend_last_frame | start_end_frame | keyframe_edit
    auto_concat: bool = False         # extend_last_frame 完成后自动与父视频离线无缝拼接
    consistency_lock: bool = True     # 自动注入 Muse 防变形、身份恒定与抗闪烁时序稳定约束


class ChatMessage(BaseModel):
    role: str
    content: str | list | None = None
    name: str | None = None
    tool_call_id: str | None = None
    tool_calls: list | None = None


class ChatRequest(BaseModel):
    """OpenAI Chat Completions 请求。

    对第三方客户端要尽量宽松：不认识字段一律忽略（Pydantic 默认行为），
    只挑我们真正用得上的读 —— 否则各种智能体各传各的参数就会 422。
    """
    model: str = "muse-spark"
    messages: list[ChatMessage] = []
    stream: bool = False
    temperature: float | None = None
    max_tokens: int | None = None
    timeout: int | None = Field(default=None, ge=1, le=600)
    prompt: str | None = None       # 兼容把 prompt 直接放顶层的客户端
    user: str | None = None
    thread_id: str | None = None
    previous_response_id: str | None = None
    # 下面这些声明出来只是为了「能读到」，muse.ai 端不做对应处理
    tools: list | None = None
    tool_choice: object | None = None
    response_format: object | None = None
    stream_options: object | None = None


class ResponsesRequest(BaseModel):
    """OpenAI Responses API（新版 Codex 默认走这个）。"""
    model: str = "muse-spark"
    input: str | list | None = None
    instructions: str | None = None
    stream: bool = False
    max_output_tokens: int | None = None
    timeout: int | None = Field(default=None, ge=1, le=600)
    tools: list | None = None
    store: bool | None = None
    user: str | None = None
    thread_id: str | None = None
    previous_response_id: str | None = None


class AccountProxy(BaseModel):
    server: str
    username: str = ""
    password: SecretStr | None = None
    use_front_proxy: bool = False

    @model_validator(mode="before")
    @classmethod
    def parse_proxy_url(cls, value):
        return split_proxy_url(value) if isinstance(value, dict) else value

    @field_validator("server")
    @classmethod
    def validate_server(cls, value):
        return normalize_server(value)

    @field_validator("username")
    @classmethod
    def validate_username(cls, value):
        if ":" in value or any(ord(c) < 32 for c in value):
            raise ValueError("Proxy username cannot contain a colon or control characters")
        try:
            value.encode("latin-1")
        except UnicodeError:
            raise ValueError("Proxy credentials must use Latin-1 characters") from None
        return value

    @field_validator("password")
    @classmethod
    def validate_password(cls, value):
        if value is not None:
            try:
                value.get_secret_value().encode("latin-1")
            except UnicodeError:
                raise ValueError("Proxy credentials must use Latin-1 characters") from None
        return value

    def configuration(self, previous=None):
        previous = previous or {}
        password = self.password.get_secret_value() if self.password is not None else None
        if password is None:
            if previous.get("server") == self.server and previous.get("username", "") == self.username:
                password = previous.get("password", "")
            elif self.username:
                raise HTTPException(400, "Enter the proxy password when changing its server or username")
            else:
                password = ""
        cfg = {"server": self.server, "username": self.username, "password": password}
        if self.use_front_proxy:
            cfg["use_front_proxy"] = True
        return cfg


class AccountRequest(BaseModel):
    label: str = ""
    remark: str = ""
    color: str = ""
    cookies: dict[str, str] = Field(default_factory=dict)
    cookie_header: str | None = None
    meta_cookies: dict[str, str] = Field(default_factory=dict)
    batch: str | None = None          # 多行文本，每行一个账号
    expires: dict[str, int] = Field(default_factory=dict)   # cookie 名 -> 过期时间戳
    proxy: AccountProxy | None = None


class AccountPatch(BaseModel):
    label: str | None = None
    remark: str | None = None
    color: str | None = None
    enabled: bool | None = None
    starred: bool | None = None
    allow_api: bool | None = None
    tags: list[str] | str | None = None
    proxy: AccountProxy | None = None
    email: str | None = None
    login_type: str | None = None
    password: str | None = None
    totp_secret: str | None = None
    totp_url: str | None = None
    verify_url: str | None = None
    region_hint: str | None = None
    login_notes: str | None = None


class CardPreviewRequest(BaseModel):
    content: str = ""


class CardEntryInput(BaseModel):
    email: str = ""
    label: str = ""
    login_type: str = ""
    password: str = ""
    totp_secret: str = ""
    totp_url: str = ""
    verify_url: str = ""
    region_hint: str = ""
    login_notes: str = ""
    remark: str = ""
    color: str = ""
    proxy_url: str = ""


class CardImportRequest(BaseModel):
    content: str = ""
    entries: list[CardEntryInput] | None = None
    skip_existing: bool = True
    overwrite_existing: bool = False
    color: str = ""
    remark: str = ""


class ProxyTestRequest(BaseModel):
    proxy: AccountProxy


class QuickLoginRequest(BaseModel):
    label: str = ""
    remark: str = ""
    color: str = ""
    account_id: str | None = None
    proxy: AccountProxy | None = None
    auto_close: bool = True
    reset_cookies: bool = True


__all__ = [
    "AccountPatch",
    "AccountProxy",
    "AccountRequest",
    "CardEntryInput",
    "CardImportRequest",
    "CardPreviewRequest",
    "ChatMessage",
    "ChatRequest",
    "ImageRequest",
    "ProxyTestRequest",
    "QuickLoginRequest",
    "ResponsesRequest",
    "VideoRequest",
]
