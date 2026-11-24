"""oneapi 网关的**媒体通道**传输层：TTS（二进制音频）与文生图（JSON）。

为什么和对话分开一份（``oneapi.py`` 走 JSON + 子进程隔离）：

- ``/v1/audio/speech`` 返回的是音频字节流，不是 JSON；
- ``/v1/images/generations`` 返回 JSON（``b64_json`` 或 ``url``），但同步出图可能几十秒；
- 两者与 ``/v1/chat/completions`` **共用同一把 ``ONEAPI_API_KEY``**、同一套端点前缀
  与错误码语义，只是载荷与响应形态不同。

端点按 OpenAI-compatible 标准实现。网关侧开通对应模型后，把 ``tts.provider`` /
``cover.ai.provider`` 切成 ``oneapi`` 即可，不需要换凭据、不需要改代码。

构造零副作用；``urlopen`` 可注入（测试不需要网络）。错误信息**刻意保留上游的
「无权使用模型 X」文案**——这正是「网关暂时没开这个模型」与「key 错了」的分界线，
不像对话链路那样只报协议码。
"""
from __future__ import annotations

import base64
import binascii
import json
import os
import socket
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from typing import Any, Callable

from .oneapi import BASE_URL, KEY_ENV, NoRedirect

MAX_RESPONSE_BYTES = 24 * 1024 * 1024
DEFAULT_TIMEOUT = 60.0

Urlopen = Callable[..., Any]


class OneAPIMediaError(RuntimeError):
    """媒体通道失败。``code`` 供编排层分流，``detail`` 带上游可诊断信息。"""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        hint = {
            "CONFIG_MISSING": f"请在服务进程设置 {KEY_ENV}。",
            "CONFIG_INVALID": "模型未配置或参数不合法。",
            "UPSTREAM_AUTH": "网关拒绝授权，请检查令牌与授权范围。",
            "UPSTREAM_TIMEOUT": "网关超时，请显式重试。",
            "MODEL_UNAVAILABLE": "网关未提供（或令牌无权使用）该模型。",
            "RATE_LIMITED": "网关限流，请稍后显式重试。",
            "ENDPOINT_UNAVAILABLE": "网关未开放该端点。",
            "UPSTREAM_ERROR": "网关请求失败。",
            "BAD_RESPONSE": "网关响应格式不符合预期。",
        }.get(code, "请求失败。")
        super().__init__(f"{code}: {hint}" + (f"（{detail}）" if detail else ""))


def _http_error(exc: urllib.error.HTTPError) -> OneAPIMediaError:
    try:
        raw = exc.read(65536)
    except Exception:  # noqa: BLE001 — 读不到 body 也要给出协议码
        raw = b""
    text = raw.decode("utf-8", "replace").strip()
    message, upstream_code = "", ""
    try:
        payload = json.loads(text)
        error = payload.get("error") if isinstance(payload, dict) else None
        if isinstance(error, Mapping):
            message = str(error.get("message") or "").strip()
            upstream_code = str(error.get("code") or "").strip()
    except (ValueError, TypeError):
        message = text
    blob = f"{upstream_code} {message}".lower()
    # 「该令牌无权使用模型：tts-1」是网关已路由、但模型/授权未开的标志，
    # 必须与真正的鉴权失败区分开——否则运维会去换一把本来有效的 key。
    if "无权使用模型" in message or "model_not_found" in blob or "model not found" in blob:
        return OneAPIMediaError("MODEL_UNAVAILABLE", message or f"HTTP {exc.code}")
    if exc.code in (401, 403):
        return OneAPIMediaError("UPSTREAM_AUTH", message or f"HTTP {exc.code}")
    if exc.code == 404:
        return OneAPIMediaError("ENDPOINT_UNAVAILABLE", message or "HTTP 404")
    if exc.code == 429:
        return OneAPIMediaError("RATE_LIMITED", message)
    if "insufficient_quota" in blob or "quota" in blob:
        return OneAPIMediaError("UPSTREAM_ERROR", message or "额度不足")
    return OneAPIMediaError("UPSTREAM_ERROR", message or f"HTTP {exc.code}")


def media_request(route: str, payload: Mapping[str, Any], *, binary: bool = False,
                  api_key_env: str = KEY_ENV, base_url: str = BASE_URL,
                  timeout: float = DEFAULT_TIMEOUT,
                  urlopen: Urlopen | None = None) -> dict[str, Any] | bytes:
    """POST 到 oneapi 媒体端点。``binary=True`` 返回原始字节，否则返回解析后的 dict。

    ``urlopen`` 注入的接口是 ``(request, timeout=...) -> context manager``，
    与 ``urllib.request`` 的 opener 一致，测试用 ``io.BytesIO`` 即可。
    """
    key = os.environ.get(api_key_env, "").strip()
    if not key:
        raise OneAPIMediaError("CONFIG_MISSING")
    if not route.startswith("/"):
        raise OneAPIMediaError("CONFIG_INVALID", f"非法 route: {route}")
    request = urllib.request.Request(
        base_url.rstrip("/") + route,
        data=json.dumps(dict(payload), ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    opener: Urlopen = urlopen or urllib.request.build_opener(NoRedirect()).open
    try:
        with opener(request, timeout=float(timeout)) as response:
            body = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise _http_error(exc) from None
    except (TimeoutError, socket.timeout):
        raise OneAPIMediaError("UPSTREAM_TIMEOUT") from None
    except OneAPIMediaError:
        raise
    except (OSError, ValueError, TypeError) as exc:
        raise OneAPIMediaError("UPSTREAM_ERROR", str(exc)) from None
    if len(body) > MAX_RESPONSE_BYTES:
        raise OneAPIMediaError("BAD_RESPONSE", "响应超过大小上限")
    if binary:
        if not body:
            raise OneAPIMediaError("BAD_RESPONSE", "响应为空（音频）")
        return body
    try:
        parsed = json.loads(body)
    except (ValueError, UnicodeDecodeError) as exc:
        raise OneAPIMediaError("BAD_RESPONSE", f"非 JSON 响应: {exc}") from None
    if not isinstance(parsed, dict):
        raise OneAPIMediaError("BAD_RESPONSE", "响应不是对象")
    if "error" in parsed:
        error = parsed.get("error") or {}
        message = str(error.get("message") if isinstance(error, Mapping) else error)
        raise OneAPIMediaError("MODEL_UNAVAILABLE" if "无权使用模型" in message
                               else "UPSTREAM_ERROR", message)
    return parsed


def extract_image(data: Mapping[str, Any], *, fetch: Callable[[str, float], bytes] | None = None,
                  timeout: float = DEFAULT_TIMEOUT) -> bytes:
    """从 ``/v1/images/generations`` 响应里取出图片字节。

    兼容两种返回：``data[0].b64_json`（内嵌，优先）与 ``data[0].url`（对象存储签名
    URL，不带 Auth 头去取）。也兼容少数网关直接把 ``b64_json`` 放在顶层。
    """
    rows = data.get("data")
    item: Mapping[str, Any] = {}
    if isinstance(rows, Sequence) and rows and isinstance(rows[0], Mapping):
        item = rows[0]
    elif isinstance(data, Mapping):
        item = data
    b64 = item.get("b64_json")
    if isinstance(b64, str) and b64.strip():
        try:
            return base64.b64decode(b64, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise OneAPIMediaError("BAD_RESPONSE", f"b64_json 解码失败: {exc}") from None
    url = item.get("url")
    if isinstance(url, str) and url.strip():
        downloader = fetch or _default_fetch
        raw = downloader(url, float(timeout))
        if not raw:
            raise OneAPIMediaError("BAD_RESPONSE", "图片 URL 返回空内容")
        return raw
    raise OneAPIMediaError("BAD_RESPONSE", "响应既没有 b64_json 也没有 url")


def _default_fetch(url: str, timeout: float) -> bytes:
    with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310 — 网关签发的 URL
        return response.read(MAX_RESPONSE_BYTES + 1)


__all__ = ["OneAPIMediaError", "media_request", "extract_image",
           "BASE_URL", "KEY_ENV", "MAX_RESPONSE_BYTES", "DEFAULT_TIMEOUT"]
