"""TTS via the oneapi gateway's OpenAI-compatible ``/v1/audio/speech`` endpoint.

与 ``volcengine-doubao`` 共处同一套 ``TTSProvider`` 契约，切换只需：

.. code-block:: yaml

    tts:
      provider: oneapi
      model: <网关的语音模型 id>       # 必填
      output_format: wav               # 必须与网关实际返回的容器一致
      options:
        voice: <网关默认音色>
        voice_map:                     # 角色 → 网关音色（可选，优先于 voice）
          bull: zh-male-...
          bear: zh-female-...

凭据复用 ``ONEAPI_API_KEY``（与对话、文生图同一把 key），不再需要
``VOLCENGINE_TTS_API_KEY``。

``supports_line_prosody = False``：OpenAI speech 只认会话级 ``speed``，逐句
pitch/volume/SSML/instruction 会被忽略甚至报错，所以编排层走批量路径，本 provider
只透传 ``speed`` 并剥掉 SSML 标签。TTS 仍是硬失败——网关没开模型时不会静音出片。
"""
from __future__ import annotations

import os
import re
from typing import Any, Mapping, Sequence

from .base import TTSJob, TTSProviderError, register_tts
from .oneapi_media import (
    DEFAULT_TIMEOUT,
    KEY_ENV,
    BASE_URL,
    OneAPIMediaError,
    media_request,
)

_SSML_TAG = re.compile(r"<[^>]+>")


class OneAPITTSProvider:
    """oneapi 语音合成。构造零副作用，依赖检查在 ``check_ready``。"""

    supports_line_prosody = False

    def __init__(self, *, model: str = "", voice: str = "",
                 voice_map: Mapping[str, str] | None = None,
                 response_format: str = "", api_key_env: str = KEY_ENV,
                 base_url: str = BASE_URL, timeout: float = DEFAULT_TIMEOUT,
                 urlopen: Any = None) -> None:
        self.model = str(model or "").strip()
        self.voice = str(voice or "").strip()
        self.voice_map = {str(k): str(v) for k, v in dict(voice_map or {}).items()}
        self.response_format = str(response_format or "").strip().lower()
        self.api_key_env = str(api_key_env or KEY_ENV).strip()
        self.base_url = str(base_url or BASE_URL).strip()
        self.timeout = float(timeout)
        self._urlopen = urlopen

    # -- 契约入口 ---------------------------------------------------------

    def check_ready(self) -> None:
        if not os.environ.get(self.api_key_env, "").strip():
            raise TTSProviderError(
                f"oneapi TTS 缺少凭据：请在服务进程设置 {self.api_key_env}")
        if not self.model:
            raise TTSProviderError(
                "oneapi TTS 缺少 tts.model：请填网关 /v1/models 里的语音模型 id")

    def synthesize_lines(self, jobs: Sequence[TTSJob]) -> None:
        for job in jobs:
            self._synthesize(job)

    # -- 实现 -------------------------------------------------------------

    def _voice_for(self, job: TTSJob) -> str:
        # label 是角色名（bull/bear），比火山的音色 id 更适合做映射键。
        return (self.voice_map.get(job.label)
                or self.voice_map.get(job.voice)
                or self.voice
                or job.voice)

    def _format_for(self, job: TTSJob) -> str:
        return self.response_format or (job.audio_format or "wav").lower()

    def _synthesize(self, job: TTSJob) -> None:
        text = _SSML_TAG.sub("", job.text) if job.use_ssml else job.text
        payload: dict[str, Any] = {
            "model": self.model,
            "input": text,
            "voice": self._voice_for(job),
            "response_format": self._format_for(job),
            "speed": float(job.speed or 1.0),
        }
        try:
            audio = media_request(
                "/audio/speech", payload, binary=True,
                api_key_env=self.api_key_env, base_url=self.base_url,
                timeout=self.timeout, urlopen=self._urlopen,
            )
        except OneAPIMediaError as exc:
            # TTS 硬失败：把网关的「无权使用模型」原样带出去，避免被误判成 key 错。
            raise TTSProviderError(f"oneapi TTS 失败（{job.label}）：{exc}") from exc
        if not isinstance(audio, bytes) or not audio:
            raise TTSProviderError(f"oneapi TTS 返回空音频（{job.label}）")
        job.out_path.parent.mkdir(parents=True, exist_ok=True)
        job.out_path.write_bytes(audio)


@register_tts("oneapi")
def oneapi_tts(source: Mapping[str, Any]) -> OneAPITTSProvider:
    options = dict(source.get("options") or {})
    return OneAPITTSProvider(
        model=str(source.get("model") or options.get("model") or ""),
        voice=str(options.get("voice") or ""),
        voice_map=options.get("voice_map"),
        response_format=str(options.get("response_format") or ""),
        api_key_env=str(options.get("api_key_env") or KEY_ENV),
        base_url=str(options.get("base_url") or BASE_URL),
        timeout=float(options.get("timeout_seconds", DEFAULT_TIMEOUT)),
        urlopen=options.get("urlopen"),
    )


__all__ = ["OneAPITTSProvider", "oneapi_tts"]
