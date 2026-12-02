"""Single dialogue gateway, bounded I/O, no replay after an ambiguous POST."""
from __future__ import annotations

import json
import math
import os
import socket
import time
import urllib.error
import urllib.request
import subprocess
import sys
from typing import Any, Callable, Mapping

from .base import LLMProviderError, register_llm

BASE_URL = "https://oneapi.wnbgj.com/v1"
KEY_ENV = "ONEAPI_API_KEY"


class OneAPIRequestError(LLMProviderError):
    def __init__(self, code: str, *, outcome_unknown: bool = False):
        self.code = code
        self.outcome_unknown = outcome_unknown
        super().__init__(f"{code}: " + {
            "CONFIG_MISSING": "请在服务进程设置 ONEAPI_API_KEY。",
            "CONFIG_INVALID": "请检查 dialogue.provider/options（仅支持 oneapi）及 timeout_seconds（有限正数）。",
            "UPSTREAM_AUTH": "网关拒绝授权，请检查令牌和授权范围。",
            "UPSTREAM_TIMEOUT": "网关超时；结果可能未知，请核对后显式重试。",
            "MODEL_UNAVAILABLE": "模型不在可用清单，请刷新并重选。",
            "QUOTA_EXCEEDED": "网关额度不足，请联系维护方。",
            "RATE_LIMITED": "网关限流，请稍后显式重试。",
            "UPSTREAM_ERROR": "网关请求失败，请检查服务状态。",
        }.get(code, "请求失败。"))

    def public(self) -> dict[str, Any]:
        return {"code": self.code, "message": str(self), "outcome_unknown": self.outcome_unknown}


def parse_timeout(value) -> float:
    if isinstance(value, bool):
        raise OneAPIRequestError("CONFIG_INVALID")
    try:
        timeout = float(value)
    except (TypeError, ValueError, OverflowError):
        raise OneAPIRequestError("CONFIG_INVALID") from None
    if not math.isfinite(timeout) or timeout <= 0:
        raise OneAPIRequestError("CONFIG_INVALID")
    return timeout


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise OneAPIRequestError("UPSTREAM_ERROR")


class OneAPIClient:
    # 总预算上限。对话配置 dialogue.timeout_seconds=300，长剧本实测 76s（max_tokens=8000），
    # 旧代码把 timeout 硬顶在 60s 会让正常剧本生成必超时（UPSTREAM_TIMEOUT，2026-11-25
    # 600185 实锤）。上限给到 300s 与配置一致；仍是有界的，子进程硬 deadline 兜底。
    MAX_TIMEOUT = 300.0
    # 单次 socket 读的阻塞上限。长剧本生成期间网关可能 60s+ 不吐字节，socket 读超时
    # 必须大于这个静默期，但要有界（防止单 read 无限挂住）；总预算由 deadline 控制。
    SOCKET_READ_TIMEOUT = 90.0
    # GET /models 的单次预算（含受监督子进程启动）。清单查询端到端实测 ~0.18s
    # （2026-12-01），但旧默认 5s 叠上一次瞬时网络抖动就出局：当晚 22:39 一次 >5s 的
    # 抖动把整轮运行（4.5 分钟预检+行情）打成裸 traceback。15s 是「抖动也活得过去」
    # 的余量，仍远小于对话的 300s 总预算。
    MODELS_TIMEOUT = 15.0
    # 幂等 GET 的重试：清单拉取无副作用、结果已知（outcome_unknown=False），重试不
    # 违反「POST 结果未知绝不重放」的红线——那条红线只管 /chat/completions。
    # 只重试瞬时类错误码；鉴权/配置/额度是确定性失败，重试只会白等。退避序列按
    # 重试序号取值，测试可整体置零免睡。
    MODELS_ATTEMPTS = 3
    MODELS_BACKOFF = (1.0, 2.0)
    RETRYABLE_GET = frozenset({"UPSTREAM_TIMEOUT", "RATE_LIMITED", "UPSTREAM_ERROR"})

    def __init__(self, model: str = "", *, base_url: str = BASE_URL, api_key_env: str = KEY_ENV,
                 urlopen: Callable[..., Any] | None = None, default_timeout: float = 60, validate_model: bool = False):
        if base_url.rstrip("/") != BASE_URL or api_key_env != KEY_ENV:
            raise OneAPIRequestError("CONFIG_INVALID")
        self.model, self.base_url, self.api_key_env = model, BASE_URL, KEY_ENV
        self._urlopen = urlopen
        self.timeout = min(parse_timeout(default_timeout), self.MAX_TIMEOUT)
        self.validate_model = validate_model
        self._model_ids: list[str] | None = None

    def _request(self, route: str, payload: dict[str, Any] | None = None, timeout: float = 5) -> dict[str, Any]:
        key = os.environ.get(KEY_ENV)
        if not key:
            raise OneAPIRequestError("CONFIG_MISSING")
        request = urllib.request.Request(BASE_URL + route,
                    data=json.dumps(payload).encode() if payload is not None else None,
                    headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
        deadline = time.monotonic() + timeout

        def read():
            assert self._urlopen is not None
            # socket 读超时只约束「单次 read 最多阻塞多久」，不能当总预算——长剧本
            # 生成期网关会静默 60s+，5s socket 超时会先于 300s 总 deadline 误触发。
            with self._urlopen(request, timeout=min(timeout, self.SOCKET_READ_TIMEOUT)) as response:
                # Read incrementally so an upstream that trickles bytes cannot extend the budget.
                body = bytearray()
                while True:
                    if time.monotonic() >= deadline:
                        raise TimeoutError()
                    part = response.read(65536)
                    if not part:
                        break
                    body.extend(part)
                    if len(body) > 8 * 1024 * 1024:
                        raise ValueError("response exceeds limit")
                return json.loads(body)

        try:
            if self._urlopen is None:
                # An isolated transport process gives socket/header/body handling a
                # hard deadline. subprocess.run kills and reaps it on timeout.
                completed = subprocess.run([sys.executable, "-m", "stocktalk.modules.providers.oneapi_http"],
                    input=json.dumps({"route": route, "payload": payload, "timeout": timeout}),
                    text=True, capture_output=True, timeout=timeout, check=True)
                envelope = json.loads(completed.stdout)
                if "error" in envelope:
                    raise OneAPIRequestError(envelope["error"]["code"],
                                             outcome_unknown=envelope["error"]["outcome_unknown"])
                return envelope["data"]
            result = read()
            if not isinstance(result, dict):
                raise ValueError("invalid envelope")
            return result
        except urllib.error.HTTPError as exc:
            code = {401: "UPSTREAM_AUTH", 403: "UPSTREAM_AUTH", 429: "RATE_LIMITED"}.get(exc.code, "UPSTREAM_ERROR")
            # Use protocol codes only; never echo upstream messages or headers.
            try:
                error_code = json.loads(exc.read(65536)).get("error", {}).get("code")
                code = {"insufficient_quota": "QUOTA_EXCEEDED", "model_not_found": "MODEL_UNAVAILABLE"}.get(error_code, code)
            except (ValueError, AttributeError, TypeError):
                pass
            raise OneAPIRequestError(code) from None
        except (TimeoutError, socket.timeout, subprocess.TimeoutExpired):
            raise OneAPIRequestError("UPSTREAM_TIMEOUT", outcome_unknown=payload is not None) from None
        except OneAPIRequestError:
            raise
        except (OSError, ValueError, TypeError, subprocess.SubprocessError):
            raise OneAPIRequestError("UPSTREAM_ERROR", outcome_unknown=payload is not None) from None

    def models(self) -> list[str]:
        """拉取模型清单。GET 幂等、结果已知，瞬时失败可安全重试；POST 仍是单次语义。"""
        data: dict[str, Any] | None = None
        for attempt in range(1, self.MODELS_ATTEMPTS + 1):
            try:
                data = self._request("/models", timeout=self.MODELS_TIMEOUT)
                break
            except OneAPIRequestError as exc:
                if exc.code not in self.RETRYABLE_GET or attempt >= self.MODELS_ATTEMPTS:
                    raise
                time.sleep(self.MODELS_BACKOFF[min(attempt - 1, len(self.MODELS_BACKOFF) - 1)])
        if not isinstance(data, dict):  # pragma: no cover - attempts>=1 恒 break 或 raise
            raise OneAPIRequestError("UPSTREAM_ERROR")
        try:
            models = sorted({row["id"] for row in data["data"] if isinstance(row["id"], str) and row["id"]})
            return models
        except (KeyError, TypeError):
            raise OneAPIRequestError("UPSTREAM_ERROR") from None

    def chat(self, system: str, message: str, *, max_tokens=None, temperature=None, timeout=None) -> str:
        request_timeout = self.timeout if timeout is None else parse_timeout(timeout)
        if self.validate_model:
            if self._model_ids is None:
                self._model_ids = self.models()
            if self.model not in self._model_ids:
                raise OneAPIRequestError("MODEL_UNAVAILABLE")
        payload: dict[str, Any] = {"model": self.model, "messages": [
            {"role": "system", "content": system}, {"role": "user", "content": message}]}
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if temperature is not None:
            payload["temperature"] = temperature
        data = self._request("/chat/completions", payload, request_timeout)
        try:
            content = data["choices"][0]["message"]["content"]
            if not isinstance(content, str):
                raise TypeError()
            return content
        except (KeyError, IndexError, TypeError):
            raise OneAPIRequestError("UPSTREAM_ERROR", outcome_unknown=True) from None


@register_llm("oneapi")
def oneapi(source: Mapping[str, Any], default_timeout: float = 60) -> OneAPIClient:
    options = dict(source.get("options") or {})
    if set(options) - {"base_url", "api_key_env"}:
        raise OneAPIRequestError("CONFIG_INVALID")
    return OneAPIClient(str(source.get("model", "")), base_url=options.get("base_url", BASE_URL),
                        api_key_env=options.get("api_key_env", KEY_ENV), default_timeout=default_timeout, validate_model=True)


def validate_dialogue(config: Mapping[str, Any]) -> None:
    source = config.get("dialogue", config)
    if source.get("provider", "oneapi") != "oneapi":
        raise OneAPIRequestError("CONFIG_INVALID")
    oneapi(source)
