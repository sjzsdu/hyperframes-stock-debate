"""Guardrails on the shipped defaults.

These are monetisation decisions, not cosmetic ones: the platforms only pay
playback revenue for landscape clips over a minute, so the defaults are pinned
here so a future edit cannot quietly switch them back.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from stocktalk.pipeline import load_config


def _config() -> dict[str, Any]:
    return load_config(None)


def test_master_canvas_is_landscape() -> None:
    """抖音/视频号的播放分成硬性要求原创横屏 ≥1 分钟。"""
    assert _config()["video"]["canvas"] == "horizontal"


def test_every_platform_names_its_preferred_canvas() -> None:
    """横版拿播放分成，竖版给竖屏社区。

    platform_canvas 同时决定「一次运行渲几版」：这里列了两种画幅，
    所以会渲出横竖两个 MP4，各平台取自己那一版。
    小红书 2026-10-07 移出 platforms（账号被官方判「AI托管运营」禁止发布，
    详见 default.yaml 注释），但 platform_canvas / ai_content_label 的能力
    配置保留——加回平台时只动 platforms 一行。
    """
    canvases = _config()["publish"]["platform_canvas"]
    assert set(canvases) == {"douyin", "bilibili", "kuaishou", "xiaohongshu", "tencent", "baijiahao"}
    assert set(canvases.values()) == {"horizontal", "vertical"}
    # 抖音/视频号的分成硬性要求原创横屏 ≥1 分钟；B站横屏生态；百家号横版才有
    # 播放分成且上传器强制横版封面。
    for platform in ("douyin", "bilibili", "tencent", "baijiahao"):
        assert canvases[platform] == "horizontal"
    # 快手激励不强制横屏且流量收益集中在竖屏；小红书同为竖屏社区。
    assert canvases["kuaishou"] == "vertical"
    assert canvases["xiaohongshu"] == "vertical"
    assert "xiaohongshu" not in _config()["publish"]["platforms"]


def test_safe_areas_cover_platform_ui() -> None:
    """安全区按用户反馈定稿。

    竖版 115×2 对称：手机（19.5:9–20:9）全屏播 9:16 视频按高铺满、左右各裁
    97–108px（2026-09-22 快手真机：side=25 时「最新价」被裁成「新价」），
    内容列 850px；25×2 是只看预览器定的旧值，已被真机裁切否掉。右缘互动
    竖排仍可能压图表下沿，真机被遮用 side_right 单独抬高。180×2 只剩
    720px、60/140 非对称都被否掉。横版顶部 120：B站播放器左上角 logo/
    标题会压住 60 的旧值。
    """
    safe = _config()["video"]["safe_area"]
    assert safe["vertical"] == {"top": 240, "bottom": 460, "side": 115}
    assert safe["horizontal"] == {"top": 120, "bottom": 100, "side": 70}


def test_vertical_captions_fit_the_safe_strip() -> None:
    """竖版字幕一行必须装进安全条（当前 115×2 边距 → 850px）。"""
    from stocktalk.modules.hyperframes_builder import CAPTION_MAX_CHARS

    assert CAPTION_MAX_CHARS * 44 + 72 <= 1080 - 2 * 115  # 44px 字号 + 36px 内边距×2


def test_captions_are_one_line_on_both_canvases() -> None:
    """一行字幕：整句换行会把版面顶上去，主画面就稳不住。"""
    assert _config()["video"]["subtitles"] == "line"


def test_target_duration_is_two_to_five_minutes() -> None:
    """时长目标 2-5 分钟：2026-09-20 用户要求用时长换内容深度。

    上限同时要落在平台允许范围内——快手 10 分钟是最紧的一条（其余抖音 15、
    视频号 30、B站 120），5 分钟留有一倍余量，不构成瓶颈。
    """
    dialogue = _config()["dialogue"]
    assert dialogue["min_duration_seconds"] >= 120
    assert dialogue["max_duration_seconds"] <= 300
    assert dialogue["max_duration_seconds"] > dialogue["min_duration_seconds"]


def test_short_form_keeps_the_one_minute_monetisation_floor() -> None:
    """抖音快评版必须 ≥1 分钟：中视频分成硬性要求「原创横屏 ≥1 分钟」。

    max_seconds 是完播率与分成时长的权衡点（88s）——调短能提完播，但 60 以下
    等于把抖音的播放分成通道关掉，和 test_master_canvas_is_landscape 同一条红线。
    """
    short = _config()["publish"]["short_form"]
    assert short["enabled"] is True
    assert short["platform"] == "douyin"
    assert short["max_seconds"] >= 60


def test_long_script_budget_gets_headroom_for_tokens_and_timeouts() -> None:
    """长片要一次性吐完 1400+ 字 JSON：token 上限和 LLM 超时必须跟着放大。"""
    dialogue = _config()["dialogue"]
    words = dialogue["max_duration_seconds"] * 4.8
    assert dialogue["max_tokens"] >= words          # 光正文就得这么多 token 量级
    assert dialogue["timeout_seconds"] >= 240


def test_ai_content_label_is_configured_for_the_cli_platforms() -> None:
    """快手与小红书走 --ai-content-label 通道，选项文案必须在配置里。

    小红书虽已移出 platforms（2026-10-07），文案保留以备加回。
    """
    label = _config()["publish"]["ai_content_label"]
    assert label["kuaishou"]
    assert label["xiaohongshu"]


def test_topic_rotation_defaults_survive_a_missed_run() -> None:
    """定时任务的选题默认值：失败上限必须 > 1，否则一次抖动就把票废掉。"""
    topics = _config()["topics"]
    assert topics["executable"] == "tongstock"
    assert topics["max_runs_per_topic"] >= 2        # 1 次失败可能只是抖动，要能重试
    assert topics["timeout_seconds"] >= 60          # 榜单是抓取多个新闻源的活儿
    assert topics["rotation_file"].startswith(".")  # 记忆文件跟渲染产物一起放 output/


def test_baijiahao_spec_needs_a_wide_cover() -> None:
    """百家号上传器强制横版封面：spec 必须带 wide，缺失会导致上传直接失败。"""
    from stocktalk.modules.publisher import PLATFORM_SPECS, cover_sizes_for

    spec = PLATFORM_SPECS["baijiahao"]
    assert dict(spec["covers"])["--thumbnail"] == "wide"
    assert "wide" in cover_sizes_for(["baijiahao"])


def test_monologue_example_config_only_switches_the_format() -> None:
    """config.monologue.yaml 是示例：它只切形态，额度/人设/封面版式都随默认走。"""
    example = Path(__file__).resolve().parents[1] / "config.monologue.yaml"
    overlaid = load_config(example)
    assert overlaid["dialogue"]["format"] == "monologue"
    defaults = _config()
    assert overlaid["dialogue"]["monologue"] == defaults["dialogue"]["monologue"]
    assert overlaid["cover"] == defaults["cover"]
    assert overlaid["publish"] == defaults["publish"]


def test_ai_cover_defaults_are_opt_in_but_not_silently_expensive() -> None:
    """AI 封面底图：默认 auto（有凭据才开）、按 ticker 复用、尺寸走封面预设。

    2026-10-28 用户要求「每个个股通过 AI 生成个性化专业封面」。默认值锁在这里，
    因为它是「每渲一期花掉几次图像生成费用」的开关——不能被顺手改成 true 或
    episode，那会让每一期、每个尺寸都重新付费。
    """
    ai = _config()["cover"]["ai"]
    assert ai["enabled"] == "auto"          # 没有凭据就静默关，不花钱也不报错
    assert ai["reuse"] == "ticker"          # 同一支股票复用一张底图
    # 2026-11-25 全链路切 oneapi 网关：封面走 wan2.7-image（原 bailian-cli + wan2.6-t2i）。
    # 模型名锁在这里，防止被顺手换成 qwen-image 系列——那会把中文标语画进底图。
    assert ai["model"] == "wan2.7-image"
    assert ai["cache_dir"] == ""            # 留空 → <output.dir>/cover-art
