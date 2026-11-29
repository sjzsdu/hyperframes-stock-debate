"""oneapi 媒体通道：TTS（/v1/audio/speech）与文生图（/v1/images/generations）。

全部注入传输，不发真实请求、不需要真 key。锁住三件事：

1. **统一凭据**：三种 AI 能力都用 ONEAPI_API_KEY，且请求头/端点正确；
2. **「暂时不行」可诊断**：403「该令牌无权使用模型 X」必须映射成
   MODEL_UNAVAILABLE 并保留原文，不能混成鉴权失败；
3. **降级契约不变**：底图失败仍静默回落纯模板封面，默认 provider 的缓存键不变。
"""
from __future__ import annotations

import base64
import io
import json
import urllib.error
from pathlib import Path
from typing import Any

import pytest

from stocktalk.modules.cover import CoverGenerator
from stocktalk.modules.cover_art import AiCoverArt, DEFAULT_AI_PROVIDER
from stocktalk.modules.providers import TTS_PROVIDERS, create_tts_provider
from stocktalk.modules.providers.base import TTSJob, TTSProviderError
from stocktalk.modules.providers.oneapi_media import (
    BASE_URL, KEY_ENV, OneAPIMediaError, extract_image, media_request,
)

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
AUDIO = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 24


class Response(io.BytesIO):
    """urllib 的响应对象：支持 with + read()。"""


def opener_returning(body: bytes):
    calls: list[tuple[Any, float | None]] = []

    def opener(req, timeout=None):
        calls.append((req, timeout))
        return Response(body)
    return opener, calls


def opener_error(code: int, payload: dict[str, Any]):
    fp = io.BytesIO(json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    def opener(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, code, "err", {}, fp)
    return opener


def json_response(data: dict[str, Any]) -> bytes:
    return json.dumps(data, ensure_ascii=False).encode("utf-8")


@pytest.fixture(autouse=True)
def _isolate_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(KEY_ENV, "fixture-only-not-a-real-key")


# ---------------------------------------------------------------------------
# 传输层
# ---------------------------------------------------------------------------

def test_binary_request_uses_the_shared_key_and_endpoint() -> None:
    opener, calls = opener_returning(AUDIO)
    result = media_request("/audio/speech", {"model": "tts-x", "input": "你好"},
                           binary=True, timeout=17, urlopen=opener)
    assert result == AUDIO
    req, timeout = calls[0]
    assert req.full_url == BASE_URL + "/audio/speech"
    assert req.get_header("Authorization") == "Bearer fixture-only-not-a-real-key"
    assert json.loads(req.data)["model"] == "tts-x"
    assert timeout == 17


def test_json_request_returns_a_dict() -> None:
    opener, _ = opener_returning(json_response({"data": [{"b64_json": "AA=="}]}))
    assert media_request("/images/generations", {"model": "img-x"},
                         urlopen=opener) == {"data": [{"b64_json": "AA=="}]}


def test_missing_key_is_config_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(KEY_ENV)
    with pytest.raises(OneAPIMediaError) as exc:
        media_request("/audio/speech", {"model": "tts-x"}, urlopen=opener_returning(AUDIO)[0])
    assert exc.value.code == "CONFIG_MISSING"


def test_token_without_model_access_is_distinct_from_auth_failure() -> None:
    """网关已路由、模型未授权——必须报 MODEL_UNAVAILABLE 且带上原文。"""
    opener = opener_error(403, {"error": {"message": "该令牌无权使用模型：tts-1",
                                          "type": "one_api_error"}})
    with pytest.raises(OneAPIMediaError) as exc:
        media_request("/audio/speech", {"model": "tts-1"}, urlopen=opener)
    assert exc.value.code == "MODEL_UNAVAILABLE"
    assert "tts-1" in exc.value.detail


def test_real_auth_failure_is_upstream_auth() -> None:
    opener = opener_error(401, {"error": {"message": "invalid token"}})
    with pytest.raises(OneAPIMediaError) as exc:
        media_request("/audio/speech", {"model": "tts-1"}, urlopen=opener)
    assert exc.value.code == "UPSTREAM_AUTH"


def test_empty_binary_and_bad_json_are_bad_response() -> None:
    with pytest.raises(OneAPIMediaError, match="BAD_RESPONSE"):
        media_request("/audio/speech", {}, binary=True,
                      urlopen=opener_returning(b"")[0])
    with pytest.raises(OneAPIMediaError, match="BAD_RESPONSE"):
        media_request("/images/generations", {},
                      urlopen=opener_returning(b"not json")[0])


def test_extract_image_handles_b64_url_and_missing() -> None:
    assert extract_image({"data": [{"b64_json": base64.b64encode(PNG).decode()}]}) == PNG
    assert extract_image({"data": [{"url": "https://signed.example/x.png"}]},
                         fetch=lambda url, timeout: PNG) == PNG
    assert extract_image({"b64_json": base64.b64encode(PNG).decode()}) == PNG
    with pytest.raises(OneAPIMediaError, match="BAD_RESPONSE"):
        extract_image({"data": [{}]})


# ---------------------------------------------------------------------------
# TTS provider
# ---------------------------------------------------------------------------

def tts_config(**options: Any) -> dict[str, Any]:
    return {"provider": "oneapi", "model": "tts-x", "output_format": "wav",
            "options": options}


def tts_job(tmp_path: Path, **overrides: Any) -> TTSJob:
    values: dict[str, Any] = dict(text="第一句话", voice="volc-voice",
                                  out_path=tmp_path / "01_bull.wav",
                                  label="bull", speed=1.0)
    values.update(overrides)
    return TTSJob(**values)


def test_tts_provider_is_registered_in_the_factory() -> None:
    assert "oneapi" in TTS_PROVIDERS
    assert create_tts_provider(tts_config()).model == "tts-x"


def test_tts_check_ready_requires_key_and_model(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = create_tts_provider(tts_config())
    provider.check_ready()
    monkeypatch.delenv(KEY_ENV)
    with pytest.raises(TTSProviderError, match=KEY_ENV):
        provider.check_ready()
    monkeypatch.setenv(KEY_ENV, "fixture-only-not-a-real-key")
    with pytest.raises(TTSProviderError, match="tts.model"):
        create_tts_provider({"provider": "oneapi"}).check_ready()


def test_tts_writes_audio_and_maps_voice_and_speed(tmp_path: Path) -> None:
    opener, calls = opener_returning(AUDIO)
    provider = create_tts_provider(tts_config(
        voice="fallback-voice", voice_map={"bull": "zh-male-a", "bear": "zh-female-b"},
        urlopen=opener))
    provider.synthesize_lines([tts_job(tmp_path, speed=1.25)])
    assert (tmp_path / "01_bull.wav").read_bytes() == AUDIO
    payload = json.loads(calls[0][0].data)
    assert payload["voice"] == "zh-male-a"          # voice_map 优先
    assert payload["speed"] == 1.25
    assert payload["response_format"] == "wav"      # 跟 tts.output_format 走
    assert payload["input"] == "第一句话"


def test_tts_injects_emotion_tag_by_label_and_filters_unknown(tmp_path: Path) -> None:
    """qwen-audio 情感标签：按 label 注入 text 开头，非法标签丢弃（2026-11-29）。"""
    opener, calls = opener_returning(AUDIO)
    provider = create_tts_provider(tts_config(
        voice_map={"bull": "v-f", "bear": "v-m"},
        emotion_tags={"bull": "excited", "bear": "serious", "narrator": "恶意标签"},
        urlopen=opener))
    provider.synthesize_lines([
        tts_job(tmp_path, label="bull", out_path=tmp_path / "b.wav"),
        tts_job(tmp_path, label="bear", out_path=tmp_path / "m.wav"),
        tts_job(tmp_path, label="narrator", out_path=tmp_path / "n.wav"),
    ])
    assert json.loads(calls[0][0].data)["input"] == "[excited]第一句话"
    assert json.loads(calls[1][0].data)["input"] == "[serious]第一句话"
    assert json.loads(calls[2][0].data)["input"] == "第一句话"   # 非法标签被过滤


def test_tts_without_emotion_tags_keeps_plain_text(tmp_path: Path) -> None:
    """未配 emotion_tags 时不注入，保持平读（兼容旧行为/cosyvoice）。"""
    opener, calls = opener_returning(AUDIO)
    provider = create_tts_provider(tts_config(voice="alloy", urlopen=opener))
    provider.synthesize_lines([tts_job(tmp_path)])
    assert json.loads(calls[0][0].data)["input"] == "第一句话"


def test_tts_falls_back_to_default_voice_and_strips_ssml(tmp_path: Path) -> None:
    opener, calls = opener_returning(AUDIO)
    provider = create_tts_provider(tts_config(voice="alloy", urlopen=opener))
    provider.synthesize_lines([tts_job(tmp_path, label="nobody", use_ssml=True,
                                       text="前半<break time=\"300ms\"/>后半")])
    payload = json.loads(calls[0][0].data)
    assert payload["voice"] == "alloy"
    assert payload["input"] == "前半后半"


def test_tts_model_unavailable_is_a_hard_failure_with_diagnosis(tmp_path: Path) -> None:
    """模型没开通 → abort，不静音出片，且错误里点名模型。"""
    opener = opener_error(403, {"error": {"message": "该令牌无权使用模型：tts-x"}})
    provider = create_tts_provider(tts_config(urlopen=opener))
    with pytest.raises(TTSProviderError) as exc:
        provider.synthesize_lines([tts_job(tmp_path)])
    assert "tts-x" in str(exc.value)
    assert not (tmp_path / "01_bull.wav").exists()


# ---------------------------------------------------------------------------
# AI 封面底图：oneapi 分支
# ---------------------------------------------------------------------------

def art_config(tmp_path: Path, **ai: Any) -> dict[str, Any]:
    return {"cover": {"ai": {"enabled": "auto", "provider": "oneapi",
                             "model": "img-x", "cache_dir": str(tmp_path), **ai}},
            "output": {"dir": "output"}}


def image_opener(payload_bytes: bytes = PNG):
    return opener_returning(json_response(
        {"data": [{"b64_json": base64.b64encode(payload_bytes).decode()}]}))


def test_cover_oneapi_enabled_depends_only_on_the_shared_key(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(KEY_ENV, "fixture-only-not-a-real-key")
    assert AiCoverArt(art_config(tmp_path)).enabled is True
    assert AiCoverArt(art_config(tmp_path), transport=image_opener()[0]).enabled is True
    monkeypatch.delenv(KEY_ENV)
    assert AiCoverArt(art_config(tmp_path)).enabled is False
    # 注入传输即视为调用方自持，即使没有 key 也允许（与 runner 契约一致）。
    assert AiCoverArt(art_config(tmp_path), transport=image_opener()[0]).enabled is True


def test_cover_oneapi_generates_caches_and_returns_data_uri(tmp_path: Path) -> None:
    opener, calls = image_opener()
    art = AiCoverArt(art_config(tmp_path), transport=opener)
    first = art.background_uri(stock_name="贵州茅台", stock_code="600519")
    second = art.background_uri(stock_name="贵州茅台", stock_code="600519")
    assert first is not None and first.startswith("data:image/png;base64,")
    assert first == second
    assert len(calls) == 1                          # 命中缓存，不再付费
    req, _ = calls[0]
    assert req.full_url == BASE_URL + "/images/generations"
    payload = json.loads(req.data)
    assert payload["model"] == "img-x"
    assert payload["size"] == "1080x1440"
    assert "贵州茅台" not in payload["prompt"]      # 合规护栏不因换供应商失效


def test_cover_oneapi_optional_fields_are_off_by_default(tmp_path: Path) -> None:
    opener, calls = image_opener()
    art = AiCoverArt(art_config(tmp_path), transport=opener)
    art.background_uri(stock_name="", stock_code="600519")
    payload = json.loads(calls[0][0].data)
    assert set(payload) == {"model", "prompt", "n", "size"}   # 只发标准四件套


def test_cover_oneapi_model_unavailable_degrades_to_template(tmp_path: Path) -> None:
    """「暂时不行」的现状：403 无权使用模型 → 静默降级，不打断出片。"""
    opener = opener_error(403, {"error": {"message": "该令牌无权使用模型：img-x"}})
    art = AiCoverArt(art_config(tmp_path), transport=opener)
    assert art.background_uri(stock_name="", stock_code="600519") is None
    assert "img-x" in art.last_error
    assert art.background_uri(stock_name="", stock_code="600519", size="wide") is None
    # 失败一次后本进程不再重试（既有契约）。


def test_default_provider_keeps_the_legacy_cache_key(tmp_path: Path) -> None:
    """显式写 provider: bailian-cli 与不写，缓存键必须完全一致（老缓存不失效）。"""
    def cfg(explicit: bool) -> dict[str, Any]:
        ai: dict[str, Any] = {"enabled": True, "cache_dir": str(tmp_path)}
        if explicit:
            ai["provider"] = DEFAULT_AI_PROVIDER
        return {"cover": {"ai": ai}, "output": {"dir": "output"}}

    bare = AiCoverArt(cfg(False))
    explicit = AiCoverArt(cfg(True))
    assert bare._cache_path("600519", "portrait", "p", 7) \
        == explicit._cache_path("600519", "portrait", "p", 7)
    # 切到 oneapi 则换键：换供应商等于换画面，不该复用旧图。
    oneapi = AiCoverArt(art_config(tmp_path))
    assert oneapi._cache_path("600519", "portrait", "p", 7) \
        != bare._cache_path("600519", "portrait", "p", 7)


def test_cover_generator_passes_the_transport_through(tmp_path: Path) -> None:
    opener, _ = image_opener()
    chrome = tmp_path / "chrome"
    chrome.write_text("")
    config = {"cover": {"chrome_path": str(chrome),
                        "ai": {"enabled": True, "provider": "oneapi", "model": "img-x",
                               "cache_dir": str(tmp_path / "art")}}}
    generator = CoverGenerator(config, art_transport=opener)
    assert generator.ai.provider == "oneapi"
    assert generator.ai._transport is opener
    assert generator.ai.background_uri(stock_name="", stock_code="600519") is not None
