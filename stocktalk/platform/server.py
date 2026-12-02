"""Loopback-only HTTP application shared by browser and desktop viewer."""
from __future__ import annotations

import argparse
import atexit
from copy import deepcopy
import fcntl
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import sys
import threading
import time
from typing import Any
from uuid import uuid4

from flask import Flask, Response, abort, jsonify, render_template, request, send_file, session
from werkzeug.exceptions import HTTPException

from stocktalk.modules.arcs import arcs_for_format
from stocktalk.modules.providers.oneapi import OneAPIClient, OneAPIRequestError, validate_dialogue
from stocktalk.modules.publisher import PLATFORM_LABELS, SauPublisher
from stocktalk.modules.stock_data import (DEFAULT_WATCHLIST_GROUP, StockDataClient,
                                          StockDataConfig, StockDataError)
from stocktalk.modules.topic_picker import TopicError, TopicPicker
from stocktalk.pipeline import load_config
from stocktalk.video_types import TypeCatalog, TypeContractError, bind_type
from .login_flow import LoginFlow
from .store import Conflict, Store
from .worker import Worker

API_VERSION = 1

# 镜像里是 pip install .[web] 非 editable 安装：server.py 位于 site-packages，
# 从 __file__ 反推只能拿到 site-packages/，桥脚本实际在 /app/runtime。
# 保留源码树优先（源码/editable 场景行为不变），容器路径作兜底；
# STOCKTALK_APP_DIR 允许覆盖容器应用根目录，便于测试与非标准部署。
APP_DIR = Path(os.environ.get("STOCKTALK_APP_DIR", "/app"))


def _login_bridge_candidates() -> tuple[Path, ...]:
    """按优先级返回登录桥脚本的所有候选路径。"""
    app_dir = Path(os.environ.get("STOCKTALK_APP_DIR") or str(APP_DIR))
    return (
        Path(__file__).resolve().parents[2] / "runtime" / "sau_login_bridge.py",
        app_dir / "runtime" / "sau_login_bridge.py",
    )


def _login_bridge_path() -> Path:
    """选中第一个存在的候选；都不存在时返回源码树路径（报错信息可点名）。"""
    candidates = _login_bridge_candidates()
    return next((path for path in candidates if path.is_file()), candidates[0])


# 网关清单混着 embedding / TTS / 生图 / VL 模型，它们的 id 不能拿去跑对话。
# 线上事故：默认选中数组第一个 `chat`，每次生成都 UPSTREAM_TIMEOUT。
# 这里只做确定性排除（不维护会过期的白名单），新对话模型自动可用。
NON_DIALOGUE_MARKERS = ("embedding", "tts", "audio", "image", "vl", "cosyvoice", "rerank")
NON_DIALOGUE_IDS = {"chat"}

# 账号名会进 cookie 文件名与 sau --account 参数；限定 ASCII 防止路径/命令行把戏。
ACCOUNT_NAME_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")


def validate_account_name(raw: object) -> str:
    name = str(raw or "").strip()
    if not ACCOUNT_NAME_RE.fullmatch(name):
        raise ValueError("账号名只能包含字母、数字、下划线和连字符，长度 1–64")
    return name


def dialogue_models(ids):
    result = []
    for model_id in ids:
        lowered = model_id.lower()
        if model_id in NON_DIALOGUE_IDS or any(marker in lowered for marker in NON_DIALOGUE_MARKERS):
            continue
        result.append(model_id)
    return result


def _tongstock_executable(configured: str = "tongstock") -> str:
    """同一台机器上 CLI 与 Web 要找到同一个 tongstock（PATH 常漏 ~/.local/bin）。"""
    value = str(configured or "tongstock")
    if Path(value).is_absolute():
        return value
    found = shutil.which(value)
    if found:
        return found
    fallback = Path.home() / ".local" / "bin" / value
    return str(fallback) if fallback.is_file() else value


# ── 生成参数：按视频形态动态 ───────────────────────────────────────────────
# PARAM_SPECS 是「可暴露的生成变量」定义库：每一项都对应流水线里真实被读取的
# 配置路径（见 apply_params），不是摆设。数据真源(require_company_data)、合规
# 声明、供应商与凭据、模型（另有下拉）依旧不上页面——这些不是偏好，是红线。
#
# STRATEGY_LAYOUT 决定每种形态暴露哪些字段：对辩有「短交锋 / 片尾接力 / 抖音
# 快评版」，独白没有第二个人可接话，这些开关就不该出现。同一字段的默认值、
# 范围、选项还会按类型契约（type.yaml）与 bind_type 后的生效配置重新派生，
# 于是切一次类型，用户看到的就是另一组真正会生效的控制项。
PARAM_GROUPS = (("script", "剧本"), ("visual", "画面与封面"),
                ("data", "素材"), ("publish", "发布"))

ARC_LABELS = {"auto": "自动（按数据挑）", "mainline": "六层主线", "crack": "裂痕式",
              "customer": "客户视角", "annual": "年报逐条", "peers": "同行对比",
              "deep_dive": "深度拆解"}

PARAM_SPECS: dict[str, dict[str, Any]] = {
    "arc": {"label": "叙事骨架", "kind": "select", "group": "script",
            "help": "决定剧本的推进方式。自动会按本期数据挑最合适的骨架；选项随视频类型变化，对辩与独白的骨架不通用。"},
    "duration_minutes": {"label": "目标时长（分钟）", "kind": "number", "group": "script",
                         "help": "成片的目标长度，上下限由该视频类型的契约决定。时长只影响剧本生成，最终成片可能有几十秒偏差。"},
    "max_line_chars": {"label": "单轮字数上限", "kind": "number", "group": "script",
                       "help": "每一轮台词的字数上限。对辩要短交锋（默认 80），独白是连讲的长段落（默认 220），范围也随类型变。"},
    "message": {"label": "本期侧重", "kind": "text", "max_length": 2000, "group": "script",
                "help": "写给编剧的选材说明，例如「重点讲毛利率与现金流的背离」。只影响选题角度，不会编造数字。"},
    "canvas": {"label": "画幅", "kind": "select", "group": "visual",
               "choices": [("horizontal", "横版 1920×1080"), ("vertical", "竖版 1080×1920")],
               "help": "横版适合桌面与 B 站，竖版适合抖音/视频号。发布时可再按平台单独覆盖。"},
    "news_limit": {"label": "资讯条数", "kind": "number", "group": "data",
                   "help": "剧本「资讯拍」引用的真实新闻条数。设为 0 则不插资讯拍，骨架会自动跳过。"},
    "risk_exchange": {"label": "片尾风险提示口播", "kind": "checkbox", "group": "script",
                      "help": "两人一人一句接力念风险提示，只有对辩形态有第二个说话人。关闭只影响口播，画面的合规提示三处仍然保留。"},
    "short_line_chars": {"label": "短回应字数上限", "kind": "number", "group": "script", "advanced": True,
                         "help": "「嗯」「有道理」「但是——」这类短回应的判定阈值（对辩特有）。命中的轮次不重画画面图板。"},
    "temperature": {"label": "发挥温度", "kind": "select", "group": "script", "advanced": True,
                    "choices": [("0.6", "0.6 严谨克制"), ("0.8", "0.8 均衡（默认）"),
                                ("1.0", "1.0 活泼"), ("1.2", "1.2 发散")],
                    "help": "剧本生成模型的采样温度。越高越容易出意外但也可能跑偏，改坏了选回 0.8 即可。"},
    "max_tokens": {"label": "剧本长度上限", "kind": "number", "group": "script", "advanced": True,
                   "help": "单次剧本生成的 token 预算（默认 8000）。长片或轮次多时可调大，太小会被截断。"},
    "opening_gate": {"label": "开场防套话", "kind": "checkbox", "group": "script", "advanced": True,
                     "help": "开场命中口头禅、hook 未过或与近几期同款句式时，自动换写法重生成一次。"},
    "subtitles": {"label": "画面字幕", "kind": "select", "group": "visual", "advanced": True,
                  "choices": [("line", "单行轮播（默认）"), ("full", "整句整块"), ("off", "不显示，交给平台")],
                  "help": "单行轮播把整句按标点切成片段逐条显示，主画面不会被字幕顶上移；横竖两版保持一致。"},
    "cover_style": {"label": "封面版式", "kind": "select", "group": "visual", "advanced": True,
                    "choices": [("auto", "跟随内容形态（默认）"), ("debate", "多空对话"), ("monologue", "单人独白版")],
                    "help": "自动会按本期形态选封面版式；写死可让整个账号统一观感。"},
    "news_days": {"label": "资讯时间窗（天）", "kind": "number", "group": "data", "advanced": True,
                  "help": "只取最近 N 天的真实资讯，0 表示不限时间。与「资讯条数」一起决定资讯拍的取材范围。"},
    "short_form_enabled": {"label": "抖音快评版", "kind": "checkbox", "group": "publish", "advanced": True,
                           "help": "对辩片专属：把开场钩子、最狠交锋与收束剪成 60-90 秒单独发抖音，台词与配音复用正片。"},
    "short_form_max_seconds": {"label": "快评版时长上限（秒）", "kind": "number", "group": "publish", "advanced": True,
                               "help": "快评版的目标秒数上限。正片本来就在预算内时不另出片，抖音直接发正片。"},
}

# 形态 → 暴露哪些参数（顺序即页面顺序）。对辩比独白多 4 项：短回应、片尾接力、
# 抖音快评版开关与时长——都是「有两个说话人」才成立的机制，独白不该看到。
STRATEGY_LAYOUT = {
    "debate": ("arc", "duration_minutes", "max_line_chars", "message", "canvas", "news_limit",
               "risk_exchange", "short_line_chars", "temperature", "max_tokens", "opening_gate",
               "subtitles", "cover_style", "news_days", "short_form_enabled", "short_form_max_seconds"),
    "monologue": ("arc", "duration_minutes", "max_line_chars", "message", "canvas", "news_limit",
                  "temperature", "max_tokens", "opening_gate", "subtitles", "cover_style", "news_days"),
}

# 失败任务不是一句错误码就完了：告诉用户发生了什么、能不能重试、下一步做什么。
# 「结果未知」类必须显式确认，防止重复生成/重复发布造成损失。
FAILURE_PLAYBOOK = {
    "UPSTREAM_TIMEOUT": {
        "category": "upstream", "title": "网关生成超时", "retryable": True, "require_ack": True,
        "summary": "上游模型在生成过程中超时，可能已经产出但没来得及回传，结果未知。",
        "actions": ["先到目标平台或产物区确认有没有已生成的成片", "确认没有重复产物后，再点「确认风险并重试」", "反复超时可换一个对话模型或缩短时长"]},
    "GENERATION_FAILED": {
        "category": "generation", "title": "生成执行失败", "retryable": True, "require_ack": False,
        "summary": "数据、渲染或媒体工具在执行中出错，未产出成片。",
        "actions": ["核对股票代码与视频类型是否匹配", "检查服务主机的 ffmpeg / oneapi 授权", "修正后直接重试，会生成一条新任务"]},
    "MODEL_UNAVAILABLE": {
        "category": "config", "title": "模型不可用", "retryable": True, "require_ack": False,
        "summary": "任务创建时选择的对话模型当前在网关不可用。",
        "actions": ["点「刷新模型」重新拉取 oneapi 清单", "改用清单里可用的对话模型后再重试"]},
    "STOCK_DATA_INCOMPLETE": {
        "category": "data", "title": "公司数据不完整", "retryable": False, "require_ack": False,
        "summary": "缺少 F10、财务或管理层数据。项目红线是不许降级或脑补，因此直接中止。",
        "actions": ["换一个数据完整的股票", "在服务主机补齐 tongstock 数据源后再生成"]},
    "COMPLIANCE_BLOCKED": {
        "category": "compliance", "title": "内容未通过合规审查", "retryable": False, "require_ack": False,
        "summary": "脚本文案触发了合规拦截，成片不会产出。",
        "actions": ["调整「本期侧重」文案，去掉荐股或收益承诺措辞", "审查通过后作为新任务重新生成"]},
    "DEPENDENCY_MISSING": {
        "category": "dependency", "title": "发布工具未就绪", "retryable": False, "require_ack": False,
        "summary": "服务端没有可用的外置 SAU，登录与发布都无法在网页内发起。",
        "actions": ["到「发布渠道」页查看具体诊断", "由部署管理员在服务端安装 SAU 后，回到页面点「开始登录」"]},
    "LOCAL_ACTION_REQUIRED": {
        "category": "auth", "title": "需要登录", "retryable": False, "require_ack": False,
        "summary": "平台登录态失效或需要人工验证。",
        "actions": ["到「发布渠道」页点开该平台，点「开始登录」", "在弹出的二维码窗口完成扫码或确认，登录状态变绿后再补发"]},
}
def _pool_limit(args, *, default: int, cap: int) -> int:
    """Parse a list-size query parameter. A bad value is a client error, never a
    500 and never an unbounded CLI call."""
    raw = args.get("limit")
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ValueError(f"limit: 需要 1–{cap} 的整数")
    if not 1 <= value <= cap:
        raise ValueError(f"limit: 需要 1–{cap} 的整数")
    return value


def _public_headline(raw: object) -> dict[str, str]:
    """Normalise one tongstock headline for the browser: snake_case, strings only."""
    item = raw if isinstance(raw, dict) else {}
    return {
        "title": str(item.get("title") or "").strip(),
        "summary": str(item.get("summary") or "").strip(),
        "source": str(item.get("source") or "").strip(),
        "publish_time": str(item.get("publishTime") or "").strip(),
        "url": str(item.get("url") or "").strip(),
        "match_reason": str(item.get("matchReason") or "").strip(),
    }


DEFAULT_PLAYBOOK = {
    "category": "other", "title": "任务未完成", "retryable": True, "require_ack": False,
    "summary": "任务执行中断，尚未产出可用成片。",
    "actions": ["查看下方错误详情", "确认没有重复产物后重试"]}


def failure_diagnosis(task):
    code = (task.get("error") or {}).get("code") or ""
    playbook = FAILURE_PLAYBOOK.get(code, DEFAULT_PLAYBOOK)
    return {"code": code, **playbook}


def _param_choices(name, video_type):
    if name == "arc":
        # 对辩与独白的骨架注册表互不通用；给错 id 会被 select_arc 静默当 auto。
        strategy = video_type.declaration["script"]["strategy"]
        return [("auto", ARC_LABELS["auto"])] + [
            (arc_id, ARC_LABELS.get(arc_id, arc_id)) for arc_id in arcs_for_format(strategy)]
    return PARAM_SPECS[name].get("choices", [])


def _param_bounds(name, video_type):
    if name == "duration_minutes":
        duration = video_type.declaration["duration"]
        return max(1, math.ceil(duration["min_seconds"] / 60)), max(1, duration["max_seconds"] // 60)
    # 生成器会硬性校验 30 <= max_line_chars <= (独白 300 / 对辩 150)；
    # UI 再按形态收窄成各自合适的区间，避免发出去才被拒。
    bounds = {
        "max_line_chars": (30, 150) if video_type.strategy == "debate" else (80, 300),
        "short_line_chars": (5, 60),
        "max_tokens": (2000, 16000),
        "news_limit": (0, 20),
        "news_days": (0, 30),
        "short_form_max_seconds": (60, 180),
    }
    return bounds.get(name)


def _effective_config(video_type, config):
    """页面默认值必须等于任务真正吃到的默认值。

    创建任务走的是 deepcopy(config) → 写 type_id → bind_type → apply_params；
    这里复刻前两步：自定义类型的 type.yaml 额度/骨架会经 bind_type 注入，
    内置 debate/monologue 则沿用 default.yaml。不这么做，「行情速览」这种
    1 分钟类型会在页面上显示 5 分钟的默认时长。
    """
    effective = deepcopy(config)
    effective.setdefault("dialogue", {})["type_id"] = video_type.id
    bind_type(effective)
    return effective


def _dialogue_values(video_type, effective):
    """复刻 DialogueGenerator.__init__ 的额度合并规则。

    独白形态会用 dialogue.monologue / MONOLOGUE_DEFAULTS 覆盖顶层，顶层
    max_line_chars=80 会被静默忽略。不复刻这一层，独白页面显示 80 字，
    生成器实际按 220 字写——参数就成了摆设。
    """
    from stocktalk.modules.dialogue_generator import MONOLOGUE_DEFAULTS
    source = dict(effective.get("dialogue", {}))
    mono = video_type.strategy == "monologue"
    overrides = dict(source.get("monologue") or {}) if mono else {}
    merged = dict(MONOLOGUE_DEFAULTS) if mono else {}
    merged.update({k: v for k, v in overrides.items() if v not in (None, "")})
    merged.update({k: v for k, v in source.items()
                   if k not in ("monologue", "format")
                   and (not mono or k not in MONOLOGUE_DEFAULTS)})
    return merged


def param_specs(video_type, config):
    """按视频形态返回这一组参数：字段集合、默认值、范围、选项全部动态。"""
    effective = _effective_config(video_type, config)
    d = _dialogue_values(video_type, effective)
    video = effective.get("video", {}) or {}
    cover = effective.get("cover", {}) or {}
    stock = effective.get("stock_data", {}) or {}
    short = (effective.get("publish", {}) or {}).get("short_form", {}) or {}
    current = {
        "arc": d.get("arc", "auto"),
        "duration_minutes": max(1, round(d.get("max_duration_seconds", 300) / 60)),
        "max_line_chars": d.get("max_line_chars", 80),
        "short_line_chars": d.get("short_line_chars", 20),
        # temperature 是下拉，值用字符串才能和 option.value 对上；写入时再转 float。
        "temperature": f'{float(d.get("temperature", 0.8)):g}',
        "max_tokens": d.get("max_tokens", 8000),
        "message": d.get("message", "") or "",
        "opening_gate": str(d.get("opening_gate", True)).lower() not in ("false", "0", "no", ""),
        "risk_exchange": d.get("risk_exchange", True) not in (False, "", None, "false", "0"),
        "canvas": video.get("canvas", "horizontal"),
        "subtitles": video.get("subtitles", "line"),
        "cover_style": cover.get("style", "auto"),
        "news_limit": stock.get("news_limit", 12),
        "news_days": stock.get("news_days", 0),
        "short_form_enabled": bool(short.get("enabled", True)),
        "short_form_max_seconds": int(short.get("max_seconds", 88)),
    }
    result = []
    for name in STRATEGY_LAYOUT.get(video_type.strategy, ()):
        spec = PARAM_SPECS[name]
        item = {"name": name, "label": spec["label"], "kind": spec["kind"],
                "help": spec["help"], "group": spec["group"],
                "advanced": bool(spec.get("advanced"))}
        if spec["kind"] == "select":
            item["choices"] = [{"value": value, "label": label} for value, label in _param_choices(name, video_type)]
        bounds = _param_bounds(name, video_type)
        if bounds:
            item["min"], item["max"] = bounds
        if spec["kind"] == "text":
            item["max_length"] = spec["max_length"]
        item["value"] = current.get(name)
        result.append(item)
    return result


def validate_params(params, video_type):
    if params is None:
        return {}
    if not isinstance(params, dict):
        raise ValueError("params 必须是对象")
    allowed = set(STRATEGY_LAYOUT.get(video_type.strategy, ()))
    unknown = set(params) - allowed
    if unknown:
        raise ValueError("当前视频类型不支持的生成参数：" + "、".join(sorted(unknown)))
    result = {}
    for name, raw in params.items():
        spec = PARAM_SPECS[name]
        kind = spec["kind"]
        if kind == "select":
            if not isinstance(raw, str) or raw not in {value for value, _ in _param_choices(name, video_type)}:
                raise ValueError(f"{name}: 取值不在允许范围内")
            if name == "temperature":
                raw = float(raw)
        elif kind == "number":
            if isinstance(raw, bool) or not isinstance(raw, int):
                raise ValueError(f"{name}: 需要整数")
            low, high = _param_bounds(name, video_type)
            if not low <= raw <= high:
                raise ValueError(f"{name}: 需要介于 {low} 和 {high} 之间")
        elif kind == "checkbox":
            if not isinstance(raw, bool):
                raise ValueError(f"{name}: 需要布尔值")
        elif kind == "text":
            if not isinstance(raw, str) or len(raw) > spec["max_length"]:
                raise ValueError(f"{name}: 文本长度不能超过 {spec['max_length']}")
            raw = raw.strip()
        result[name] = raw
    return result


def apply_params(config, params):
    """在 bind_type 之后调用：用户显式选择的参数优先于类型默认值。

    每个分支都写进流水线真正读取的路径（见 pipeline / dialogue_generator /
    hyperframes_builder / cover / tts）。没有消费点的变量不许进白名单。
    """
    dialogue = config.setdefault("dialogue", {})
    for name, value in params.items():
        if name == "arc":
            dialogue["arc"] = value
        elif name == "duration_minutes":
            seconds = value * 60
            dialogue.update(min_duration_seconds=seconds, max_duration_seconds=seconds)
            # 独白层有自己的额度，只写顶层会被它盖掉（CLI 的已知坑）。
            dialogue.setdefault("monologue", {}).update(min_duration_seconds=seconds, max_duration_seconds=seconds)
        elif name in ("max_line_chars", "short_line_chars", "max_tokens", "temperature",
                      "opening_gate", "message"):
            dialogue[name] = value
            # 独白形态会忽略顶层 max_line_chars，必须同时写 monologue 层才生效。
            if name == "max_line_chars":
                dialogue.setdefault("monologue", {})[name] = value
        elif name == "risk_exchange":
            dialogue["risk_exchange"] = value
            dialogue.setdefault("monologue", {})["risk_exchange"] = value
        elif name in ("canvas", "subtitles"):
            config.setdefault("video", {})[name] = value
        elif name == "cover_style":
            config.setdefault("cover", {})["style"] = value
        elif name in ("news_limit", "news_days"):
            config.setdefault("stock_data", {})[name] = value
        elif name in ("short_form_enabled", "short_form_max_seconds"):
            short = config.setdefault("publish", {}).setdefault("short_form", {})
            short["enabled" if name == "short_form_enabled" else "max_seconds"] = value


def reject_inline_credentials(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key).lower() in {"api_key", "access_token", "refresh_token", "token", "password", "cookie", "cookies", "secret", "client_secret", "authorization"} and item:
                raise ValueError("凭据只能通过服务进程环境或私有账号目录注入，禁止在配置中存储明文")
            reject_inline_credentials(item)
    elif isinstance(value, list):
        for item in value:
            reject_inline_credentials(item)


def create_app(config=None, *, root=Path(".platform"), origin="http://127.0.0.1:8765", models=None,
               pipeline_factory=None, publisher_factory=SauPublisher, demo=False):
    config = deepcopy(config if config is not None else load_config())
    reject_inline_credentials(config)
    validate_dialogue(config)
    app = Flask(__name__)
    app.secret_key = secrets.token_bytes(32)
    app.config.update(MAX_CONTENT_LENGTH=16384, SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Strict")
    store = Store(Path(root))
    catalog = TypeCatalog(config.get("video_types_dir"))
    provider = OneAPIClient()
    get_models = models or provider.models
    worker = Worker(store, publisher_factory=publisher_factory, **({"pipeline_factory": pipeline_factory} if pipeline_factory else {}))
    app.extensions.update(store=store, worker=worker, catalog=catalog)

    publish_cfg = config.get("publish", {}) or {}

    # ── 运营账号 ────────────────────────────────────────────────────────
    # 账号注册表在 SQLite；登录态仍在 sau_dir/cookies/{platform}_{account}.json。
    # 首次升级（账号表为空）把配置里和磁盘上已有的账号一次性迁进来，之后注册表
    # 就是唯一真源：删除账号不会因残留 cookie 在重启后复活。
    enabled_platforms = list(publish_cfg.get("platforms") or PLATFORM_LABELS)

    def cookie_dir() -> Path:
        return (Path(publish_cfg.get("sau_dir") or (Path.home() / ".local/share/stocktalk/sau"))
                / "cookies").expanduser()

    def has_cookie(platform: str, account: str) -> bool:
        return (cookie_dir() / f"{platform}_{account}.json").is_file()

    def cookie_names() -> set[str]:
        directory = cookie_dir()
        if not directory.is_dir():
            return set()
        names: set[str] = set()
        for platform in enabled_platforms:
            prefix = platform + "_"
            for path in directory.glob(f"{prefix}*.json"):
                name = path.stem[len(prefix):]
                if ACCOUNT_NAME_RE.fullmatch(name):
                    names.add(name)
        return names

    def seed_accounts() -> None:
        fresh_install = not store.accounts()
        # 配置里的账号始终可用，即使表里已有别的账号（CLI 改了配置名也能直接用）。
        configured = [publish_cfg.get("account") or "default"]
        configured += list((publish_cfg.get("accounts") or {}).values())
        for raw in configured:
            try:
                store.add_account(validate_account_name(raw))
            except ValueError:
                continue
        # 历史 cookie 只在首次升级时迁入；之后注册表是唯一真源，删掉的账号
        # 不会因为有残留 cookie 而在重启后复活。
        if not fresh_install:
            return
        for raw in sorted(cookie_names()):
            try:
                store.add_account(validate_account_name(raw))
            except ValueError:
                continue

    seed_accounts()

    # 选题池：tongstock 是唯一真源。榜单/自选分别缓存，避免每次切 tab 都拉起
    # CLI；失败不进缓存，下一次请求立刻重读。force=1 用于页面上的「刷新」。
    topics_cfg = config.get("topics", {}) or {}
    tongstock = _tongstock_executable(str(topics_cfg.get("executable") or "tongstock"))
    picker = TopicPicker({"topics": {**topics_cfg, "executable": tongstock},
                          "output": config.get("output", {})})
    watch_client = StockDataClient(StockDataConfig(
        executable=tongstock, retries=0,
        timeout_seconds=float(topics_cfg.get("watchlist_timeout_seconds", 60))))
    watch_group = str(topics_cfg.get("watchlist_group") or DEFAULT_WATCHLIST_GROUP)
    topic_ttl = float(topics_cfg.get("cache_seconds", 300))
    watch_ttl = float(topics_cfg.get("watchlist_cache_seconds", 60))
    pool_cache: dict[str, tuple[float, Any]] = {}

    def pool_read(key: str, ttl: float, load):
        now = time.monotonic()
        cached = pool_cache.get(key)
        if cached and now - cached[0] < ttl and request.args.get("force") != "1":
            return cached[1]
        value = load()
        pool_cache[key] = (now, value)
        return value

    def _invalidate_probe(platform, account):
        # 登录成功后旧探活结论作废；前端紧接着会重新预检。
        if app.extensions.get("probe_account") == account:
            app.extensions.get("probe", {}).pop(platform, None)

    app.extensions["login_flow"] = LoginFlow(
        timeout=float(publish_cfg.get("login_timeout_seconds", 300)),
        qrcode_timeout=float(publish_cfg.get("login_qrcode_timeout_seconds", 60)),
        browser_dir=store.root / "browser-runtime",
        on_success=_invalidate_probe)

    @app.before_request
    def protect():
        if request.host != origin.split("://", 1)[1] or request.headers.get("Origin", origin) != origin:
            abort(403)
        if request.headers.get("Sec-Fetch-Site") == "cross-site":
            abort(403)
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            expected = session.get("csrf")
            if not expected or not secrets.compare_digest(request.headers.get("X-CSRF-Token", ""), expected):
                abort(403)
            if (Path(root) / "RECOVERY_REQUIRED").exists():
                raise Conflict("执行器恢复待确认；请先确认旧子进程已退出，再用 --ack-recovery 启动")

    @app.after_request
    def headers(response):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; media-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        return response

    @app.errorhandler(Exception)
    def error(exc):
        if isinstance(exc, OneAPIRequestError):
            return jsonify(error=exc.public()), 503
        if isinstance(exc, (TopicError, StockDataError)):
            return jsonify(error={"code": "TONGSTOCK_UNAVAILABLE", "message": str(exc)}), 503
        if isinstance(exc, Conflict):
            return jsonify(error={"code": "CONFLICT", "message": str(exc)}), 409
        if isinstance(exc, (TypeContractError, ValueError)):
            return jsonify(error={"code": "INVALID_INPUT", "message": str(exc)}), 400
        if isinstance(exc, HTTPException):
            return jsonify(error={"code": "FORBIDDEN" if exc.code == 403 else "HTTP_ERROR",
                                  "message": "无权限，请从本机同源页面重新进入" if exc.code == 403 else "请求无效或资源不存在"}), exc.code
        return jsonify(error={"code": "INTERNAL_ERROR", "message": "服务未完成请求，请检查本机配置"}), 500

    @app.get("/")
    @app.get("/desktop")
    def home():
        session.setdefault("csrf", secrets.token_urlsafe(32))
        return render_template("index.html", csrf=session["csrf"], desktop=request.path == "/desktop", platforms=PLATFORM_LABELS, demo=demo)

    @app.get("/favicon.ico")
    def favicon():
        # Some browsers/WebKit still probe the root path even when the page
        # declares /static icons; serve the same multi-size ICO instead of 404.
        return app.send_static_file("favicon.ico")

    @app.get("/health")
    def health():
        return jsonify(status="recovery_required" if (Path(root) / "RECOVERY_REQUIRED").exists() else "ok", api_version=API_VERSION, version="0.1.0")

    @app.get("/api/types")
    def types():
        return jsonify(types=[t.public() for t in catalog.types.values()], diagnostics=catalog.diagnostics)

    @app.get("/api/models")
    def model_list():
        available = dialogue_models(get_models())
        configured = config.get("dialogue", {}).get("model")
        default = configured if configured in available else (available[0] if available else "")
        return jsonify(models=[{"id": m, "capability": "chat"} for m in available],
                       default=default, source="oneapi")

    @app.get("/api/topics")
    def topic_pool():
        """当日 tongstock 热门榜；每条自带当日资讯，published 取自守护进程的轮转账本。"""
        limit = _pool_limit(request.args, default=10, cap=50)

        def load():
            used = picker.ledger() or {}
            items = []
            for topic in picker.topics(top=limit, refresh=request.args.get("force") == "1"):
                raw = used.get(topic.code) if isinstance(used, dict) else None
                record = raw if isinstance(raw, dict) else {}
                items.append({"rank": topic.rank, "code": topic.code, "name": topic.name,
                              "mentions": topic.mentions, "hot_score": topic.hot_score,
                              "published": bool(record.get("published")),
                              "runs": int(record.get("runs") or 0),
                              "headlines": [_public_headline(h) for h in getattr(topic, "headlines", ())]})
            return {"items": items, "limit": limit}
        # 数量参与缓存键：把 10 改成 50 必须真的重取榜单，不能复用上一次的结果。
        return jsonify(pool_read(f"topics:{limit}", topic_ttl, load))

    @app.get("/api/watchlist")
    def watchlist_pool():
        """tongstock 自选（最新在前）；auto_added 标记 CLI 自动回写的历史条目。"""
        limit = _pool_limit(request.args, default=30, cap=100)

        def load():
            entries = watch_client.get_watchlist(watch_group)
            return {"group": watch_group, "items": entries[:limit], "total": len(entries),
                    "limit": limit}
        return jsonify(pool_read(f"watchlist:{limit}", watch_ttl, load))

    @app.get("/api/params")
    def params():
        requested = request.args.get("type_id", "")
        video_type = catalog.get(requested) if requested else next(
            (t for t in catalog.types.values() if t.declaration.get("status") == "enabled"), None)
        if video_type is None:
            raise ValueError("没有可用的视频类型")
        # groups/labels 一起下发：前端按组分区渲染，任务详情的参数摘要也用
        # 同一份 label 映射，避免参数增删时两处硬编码各自漂移。
        return jsonify(type_id=video_type.id, strategy=video_type.strategy,
                       groups=[{"id": g, "label": label} for g, label in PARAM_GROUPS],
                       labels={name: spec["label"] for name, spec in PARAM_SPECS.items()},
                       params=param_specs(video_type, config))

    @app.route("/api/tasks", methods=["GET", "POST"])
    def tasks():
        if request.method == "GET":
            return jsonify(tasks=store.list(request.args.to_dict()))
        data = request.get_json()
        if not isinstance(data, dict) or set(data) - {"stock", "type_id", "model", "params"}:
            raise ValueError("仅接受 stock/type_id/model/params")
        if not re.fullmatch(r"[0-9]{6}", str(data.get("stock", ""))):
            raise ValueError("stock: 请输入六位股票代码")
        t = catalog.get(str(data.get("type_id", "")))
        if data.get("model") not in get_models():
            raise OneAPIRequestError("MODEL_UNAVAILABLE")
        params = validate_params(data.get("params"), t)
        key = request.headers.get("Idempotency-Key", "")
        if not key or len(key) > 128:
            raise ValueError("Idempotency-Key: 需要 1–128 字符")
        snapshot_config = deepcopy(config)
        snapshot_config.setdefault("dialogue", {}).update(type_id=t.id, model=data["model"])
        bind_type(snapshot_config)
        apply_params(snapshot_config, params)
        snapshot_config["_frozen_type"] = t.public()
        snapshot_config["output"] = {}
        # params 随 request 进幂等 fingerprint：同股票同模型但参数不同必须是两条任务。
        snapshot = {"config": snapshot_config, "params": params, "type": t.public(),
                    "api_version": API_VERSION}
        task_id, created = store.create(key, data, snapshot)
        return jsonify(id=task_id, status="queued" if created else (store.get(task_id) or {})["status"]), 202 if created else 200

    def require_task(task_id, *, private=False):
        task = store.get(task_id, private=private)
        if task is None:
            abort(404)
        return task

    @app.get("/api/tasks/<task_id>")
    def detail(task_id):
        return jsonify(require_task(task_id))

    @app.get("/api/tasks/<task_id>/diagnosis")
    def diagnosis(task_id):
        """失败任务的处置建议：发生了什么、能不能重试、下一步做什么。"""
        task = require_task(task_id)
        if task["status"] not in ("failed", "interrupted"):
            return jsonify(task_id=task_id, status=task["status"], retryable=False,
                           title="任务仍在进行", summary="这条任务还没有失败，暂时不需要处置。", actions=[])
        return jsonify(task_id=task_id, status=task["status"], **failure_diagnosis(task))

    @app.post("/api/tasks/<task_id>/retry")
    def retry_task(task_id):
        """显式重试：创建一条参数完全相同的新任务，不覆盖原任务，便于对比。"""
        task = require_task(task_id, private=True)
        if task["status"] not in ("failed", "interrupted"):
            raise Conflict("只有失败或已中断的任务可以重试")
        plan = failure_diagnosis(task)
        if not plan["retryable"]:
            raise Conflict(plan["summary"])
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            raise ValueError("请求体必须是对象")
        if plan["require_ack"] and data.get("acknowledge_unknown") is not True:
            raise Conflict("该失败的结果可能未知，必须显式确认没有重复产物后才能重试")
        snapshot = task.get("snapshot") or {}
        request_data = {"stock": task["stock"], "type_id": task["type_id"], "model": task["model"],
                        "params": snapshot.get("params", {}) if isinstance(snapshot, dict) else {}}
        if request_data["model"] not in get_models():
            raise OneAPIRequestError("MODEL_UNAVAILABLE")
        # 每次显式点击都产生新 key，避免被幂等去重成旧任务。
        new_id, created = store.create("retry-" + uuid4().hex, request_data, snapshot)
        return jsonify(id=new_id, from_task=task_id, status="queued", created=created), 202

    @app.get("/api/tasks/<task_id>/artifacts/<artifact_id>")
    def artifact(task_id, artifact_id):
        path = store.artifact(artifact_id, task_id)
        if path is None:
            abort(404)
        # Never execute generated project/review HTML as same-origin application code.
        return send_file(path, as_attachment=path.suffix.lower() not in (".mp4", ".png", ".jpg", ".wav", ".mp3"))

    def unified_account(requested=None):
        """所有渠道共用一个运营账号，名字必须来自注册表（未新增的账号不可用）。"""
        publish = config.get("publish", {}) or {}
        raw = requested or publish.get("account")
        if not raw:
            legacy = [str(v) for v in (publish.get("accounts") or {}).values() if v]
            raw = legacy[0] if legacy and len(set(legacy)) == 1 else None
        name = validate_account_name(raw or "default")
        if name not in store.accounts():
            raise ValueError(f"账号 {name} 尚未添加，请先在「发布渠道」页新增")
        return name

    def publisher_config(account):
        """发布器仍按平台读 accounts；把统一账号写进每个平台，保持 CLI 行为不变。"""
        cfg = deepcopy(config)
        publish = cfg.setdefault("publish", {})
        publish["account"] = account
        publish["accounts"] = {p: account for p in PLATFORM_LABELS}
        return cfg

    def account_options(account=None):
        """统一账号候选来自注册表，不再靠 cookie 交集猜。"""
        options = store.accounts()
        if account and account not in options:
            options.insert(0, account)
        return options

    def account_records(account):
        """给渠道页的账号概览：逐平台是否已有 cookie（不等于探活成功）。"""
        return [{"name": name, "current": name == account,
                 "default": name == str(publish_cfg.get("account") or "default"),
                 "logged_in": [p for p in enabled_platforms if has_cookie(p, name)],
                 "total": len(enabled_platforms)}
                for name in account_options(account)]

    @app.route("/api/accounts", methods=["GET", "POST"])
    def accounts():
        """运营账号注册表；登录态不经过 API，只按名字汇总 cookie 出现情况。"""
        account = unified_account(request.args.get("account"))
        if request.method == "GET":
            return jsonify(accounts=account_records(account), current=account,
                           default=str(publish_cfg.get("account") or "default"))
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict) or set(data) - {"name"}:
            raise ValueError("仅接受 name 字段")
        name = validate_account_name(data.get("name"))
        created = store.add_account(name)
        return jsonify(name=name, created=created), 201 if created else 200

    @app.delete("/api/accounts/<name>")
    def remove_account(name):
        name = validate_account_name(name)
        if name == str(publish_cfg.get("account") or "default"):
            raise Conflict("配置中的默认账号不能删除")
        if not store.remove_account(name):
            abort(404)
        return jsonify(name=name, deleted=True)

    @app.get("/api/publish/status")
    def publish_status():
        """渠道与登录态；账号是全局的，探活结果按账号缓存，不在此处同步跑。"""
        account = unified_account(request.args.get("account"))
        publisher = publisher_factory(publisher_config(account))
        try:
            publisher._require_sau()
            tool_ready = True
        except Exception:
            tool_ready = False
        probe = app.extensions.get("probe", {}) if app.extensions.get("probe_account") == account else {}
        platforms = []
        for platform, label in PLATFORM_LABELS.items():
            result = probe.get(platform) or {}
            if not tool_ready:
                state, message = "unavailable", "发布工具未安装，请在服务主机配置外置 SAU"
            elif result.get("runtime_error"):
                state, message = "unknown", "浏览器运行环境异常，登录状态未知"
            elif result.get("timed_out"):
                state, message = "unknown", "探活超时（不等于失效），请重试"
            elif result.get("ok"):
                state, message = "ready", "已登录，可发布"
            elif result.get("checked_at"):
                state, message = "action_required", "需要重新登录"
            else:
                state, message = "unchecked", "尚未探活"
            suffix = f" --account {account}" if account != "default" else ""
            next_action = {
                "unavailable": "服务端未安装发布工具（SAU），网页无法发起登录；需在部署环境安装后再复核",
                "action_required": "点「开始登录」，在弹出的二维码窗口里用 App 扫码或确认即可，无需接触主机",
                "unknown": "探活超时不等于登录失效，点「检查登录状态」复核",
                "unchecked": "点「检查登录状态」做一次探活",
                "ready": "无需操作，可以发布",
            }[state]
            if result.get("runtime_error"):
                next_action = "请先修复服务主机的浏览器运行环境，再检查登录状态；当前无法判定 cookie 是否失效"
            if platform == "bilibili" and state == "action_required":
                # B站由服务主机用伪终端驱动 biliup，二维码回传网页；不要再提示去开终端。
                next_action = ("点「开始登录」，网页会显示 B站二维码；用 B站 App 扫码并在手机上确认，"
                               "等服务主机写入 cookie 即完成，无需打开终端")
            platforms.append({
                "id": platform, "label": label, "state": state,
                "message": result.get("detail") or message,
                "checked_at": result.get("checked_at"),
                "login_command": f"sau {platform} login" + suffix,
                "next_action": next_action,
            })
        return jsonify(platforms=platforms, account=account, accounts=account_options(account),
                       tool_ready=tool_ready, checked_at=app.extensions.get("probe_checked_at"))

    @app.post("/api/preflight")
    def preflight():
        from datetime import datetime, timezone
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            raise ValueError("请求体必须是对象")
        selected = data.get("platforms")
        if not isinstance(selected, list) or not selected or any(p not in PLATFORM_LABELS for p in selected):
            raise ValueError("请选择支持的平台")
        account = unified_account(data.get("account"))
        publisher = publisher_factory(publisher_config(account))
        stamp = datetime.now(timezone.utc).isoformat()
        probe = app.extensions.setdefault("probe", {})
        if app.extensions.get("probe_account") != account:
            probe.clear()
        app.extensions["probe_account"] = account
        try:
            publisher._require_sau()
        except Exception as exc:
            # 缺依赖是「查不了」，不是接口故障：返回结构化结果让渠道卡片显示未就绪，
            # 别再抛 503 把整页变成一个红色错误条。
            detail = f"发布工具未就绪：{exc}"
            for platform in selected:
                probe[platform] = {"ok": False, "timed_out": False, "detail": detail, "checked_at": stamp}
            app.extensions["probe_checked_at"] = stamp
            return jsonify(tool_ready=False, account=account,
                           platforms={p: {"ok": False, "code": "DEPENDENCY_MISSING",
                                          "message": "服务主机没有可用的外置 SAU；安装并配置 publish.sau_dir/sau_executable 后再复核"}
                                      for p in selected})
        checks = publisher.check_platforms(selected)
        for platform, result in checks.items():
            probe[platform] = {**result, "checked_at": stamp}
        app.extensions["probe_checked_at"] = stamp
        reports = {}
        for platform, result in checks.items():
            if result["ok"]:
                code, message = "READY", "可发布"
            elif result.get("runtime_error"):
                code, message = "RUNTIME_ERROR", "浏览器运行环境异常，请修复后复核，登录状态未知"
            elif result.get("timed_out"):
                code, message = "STATUS_UNKNOWN", "探活超时，登录状态未知，请重试"
            else:
                code, message = "LOCAL_ACTION_REQUIRED", "需要登录：点开渠道卡片，用「开始登录」在弹出的二维码窗口完成扫码"
            reports[platform] = {"ok": bool(result["ok"]), "code": code, "message": message}
        return jsonify(tool_ready=True, account=account, platforms=reports)

    def _login_runtime(publisher, sau):
        """从 publish.sau_dir/sau_executable 推出桥脚本与 SAU venv 的 python。"""
        configured = config.get("publish", {}) or {}
        sau_dir = Path(getattr(publisher, "sau_dir", None) or configured.get("sau_dir")
                       or Path.home() / ".local/share/stocktalk/sau").expanduser()
        if not sau_dir.is_absolute():
            sau_dir = sau_dir.resolve()
        python_exe = sau_dir / ".venv" / "bin" / "python"
        executable = Path(str(sau))
        if executable.is_absolute() and executable.name == "sau":
            # 与 sau_executable 同一个 venv，避免桥脚本和发布器读到两套 SAU。
            python_exe = executable.with_name("python")
        return sau_dir, python_exe, _login_bridge_path()

    @app.post("/api/publish/login")
    def publish_login():
        """起一个后台登录会话，立刻返回 session_id；二维码/验证码走轮询接口。

        服务端没有显示环境，浏览器窗口与终端二维码用户都看不到，所以改为
        SAU venv 里的桥脚本把二维码 png 读成 data URL、把短信挑战变成事件。
        同一时刻只允许一个会话，沿用 login_lock；冲突返回结构化 409。
        """
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            raise ValueError("请求体必须是对象")
        platform = data.get("platform")
        if platform not in PLATFORM_LABELS:
            raise ValueError("请选择支持的平台")
        account = unified_account(data.get("account"))
        publisher = publisher_factory(publisher_config(account))
        try:
            sau = publisher._require_sau()
        except Exception as exc:
            # 缺工具同样是「发不了」而非接口故障：返回结构化结果，
            # 前端据此禁用登录按钮并说明原因，不再把整页刷成报错。
            return jsonify(tool_ready=False, ok=False, code="DEPENDENCY_MISSING",
                           account=account,
                           message="服务端没有可用的发布工具（SAU），无法发起登录",
                           detail=str(exc))
        sau_dir, python_exe, bridge = _login_runtime(publisher, sau)
        if not python_exe.is_file() or not bridge.is_file():
            # 线上排查必须看到「实际找过哪里」：只报 python 路径会把人误导到 SAU venv，
            # 真正的坑是 site-packages 里没有 runtime/ 而 /app/runtime 有。
            checked = "；".join(str(path) for path in _login_bridge_candidates())
            return jsonify(tool_ready=False, ok=False, code="DEPENDENCY_MISSING",
                           account=account,
                           message="外置 SAU 运行时缺少登录桥或 venv python，无法发起网页登录",
                           detail=f"python: {python_exe}；桥候选路径: {checked}")
        lock = app.extensions.setdefault("login_lock", threading.Lock())
        if not lock.acquire(blocking=False):
            raise Conflict("已有登录流程正在进行，请等它结束后再试")
        try:
            owner = session.get("login_owner") or secrets.token_urlsafe(24)
            session["login_owner"] = owner
            headless = bool((config.get("publish", {}) or {}).get("headless", True))
            flow = app.extensions["login_flow"]
            # 把 watchdog 预算告诉桥脚本：它要提前收尾，才能把带「最后页面/风控」
            # 的诊断 timeout 事件发回来，而不是被 300s 硬杀成一句空泛提示。
            command = [str(python_exe), str(bridge),
                       "--platform", platform, "--account", account,
                       "--circuit-dir", str(sau_dir),
                       "--timeout-seconds", f"{flow.timeout:g}",
                       "--headless" if headless else "--headed"]
            login = flow.start(
                platform=platform, account=account, owner=owner,
                command=command, cwd=sau_dir, code_path=sau_dir / "verify_code.txt",
                action_path=sau_dir / "login_action.json", release=lock.release)
            return jsonify(session_id=login.session_id, tool_ready=True,
                           platform=platform, account=account), 202
        except Exception:
            lock.release()
            raise

    @app.get("/api/publish/login/status")
    def publish_login_status():
        """登录会话状态；二维码是 data URL，cookie json 绝不回传前端。"""
        try:
            result = app.extensions["login_flow"].status(
                request.args.get("session", ""), session.get("login_owner", ""))
        except LookupError:
            abort(404)
        return jsonify(result)

    @app.post("/api/publish/login/code")
    def publish_login_code():
        """把短信验证码写进 SAU 运行时根目录的 verify_code.txt。"""
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            raise ValueError("请求体必须是对象")
        raw = data.get("code")
        try:
            result = app.extensions["login_flow"].submit_code(
                str(data.get("session") or ""), session.get("login_owner", ""),
                raw if isinstance(raw, str) else "")
        except LookupError:
            abort(404)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
        return jsonify(result)

    @app.post("/api/publish/login/action")
    def publish_login_action():
        """网页代操作服务端那个活页面：刷新二维码，或按坐标点一下（确认 / 风控）。"""
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            raise ValueError("请求体必须是对象")
        action = {key: data[key] for key in ("type", "x", "y") if key in data}
        try:
            result = app.extensions["login_flow"].submit_action(
                str(data.get("session") or ""), session.get("login_owner", ""), action)
        except LookupError:
            abort(404)
        return jsonify(result)

    @app.post("/api/publish/login/cancel")
    def publish_login_cancel():
        """关掉登录弹窗就取消会话，立刻释放互斥锁，不必等满 5 分钟。"""
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            raise ValueError("请求体必须是对象")
        try:
            result = app.extensions["login_flow"].cancel(
                str(data.get("session") or ""), session.get("login_owner", ""))
        except LookupError:
            abort(404)
        return jsonify(result)

    @app.get("/api/publish/login/view")
    def publish_login_view():
        """活页面 JPEG 走独立接口，避免把上百 KB 的 base64 塞进每 2s 的状态轮询。"""
        try:
            image = app.extensions["login_flow"].view(
                request.args.get("session", ""), session.get("login_owner", ""))
        except LookupError:
            abort(404)
        if image is None:
            abort(404)
        body, mime = image
        response = Response(body, mimetype=mime)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.route("/api/tasks/<task_id>/publications", methods=["GET", "POST"])
    def publications(task_id):
        task = require_task(task_id)
        if request.method == "GET":
            return jsonify(task_id=task_id, publications=store.publications(task_id))
        if task["status"] != "succeeded":
            raise Conflict("请先生成并审阅成片")
        data = request.get_json()
        if not isinstance(data, dict) or set(data) - {"platform", "schedule", "ai_declaration", "reviewed", "retry_of", "account"}:
            raise ValueError("发布字段不合法")
        platform = data.get("platform")
        if platform not in PLATFORM_LABELS or data.get("reviewed") is not True or type(data.get("ai_declaration")) is not bool:
            raise ValueError("请选择平台，并确认已审阅成片及 AI 声明")
        if "account" in data and not isinstance(data["account"], (str, type(None))):
            raise ValueError("账户名只能是字符串")
        if task["result"].get("approved_script", {}).get("type_compliance", {}).get("ai_declaration") and not data["ai_declaration"]:
            raise ValueError("此类型要求声明 AI 生成内容")
        schedule = data.get("schedule") or None
        if schedule is not None:
            from stocktalk.modules.publisher import parse_publish_at
            schedule = parse_publish_at(str(schedule).replace("T", " "))
        account = unified_account(data.get("account"))
        # 按「本次要发的平台」校验，不再要求新账号先把所有渠道都登录一遍。
        # cookie 目录里一个账号都没有时（沙箱/未装 SAU）保持放行，由 Worker 探活兜底。
        if cookie_names() and not has_cookie(platform, account):
            raise ValueError(f"账号 {account} 还没有 {PLATFORM_LABELS[platform]} 的已登录 cookie，请先为该账号登录该平台")
        options = {"schedule": schedule, "ai_declaration": data["ai_declaration"],
                   "canvas": config.get("publish", {}).get("platform_canvas", {}).get(platform, task["result"]["canvas"])}
        publication_id = store.publish(task_id, platform, account, options, data.get("retry_of"))
        return jsonify(id=publication_id, task_id=task_id, status="pending"), 202

    return app


def main(argv=None):
    parser = argparse.ArgumentParser(description="股票视频工作台 · 本机共享服务")
    parser.add_argument("--config")
    parser.add_argument("--data-dir", default=".platform")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--demo", action="store_true", help="固定行情/媒体与沙箱发布；不调用真实服务")
    parser.add_argument("--ack-recovery", action="store_true", help="仅在人工确认旧执行器及子进程退出后使用")
    args = parser.parse_args(argv)
    config = load_config(args.config)
    root = Path(args.data_dir).resolve()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = (root / "service.lock").open("a+")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        parser.error("数据目录已被另一个服务占用")
    origin = f"http://127.0.0.1:{args.port}"
    extra = {}
    if args.demo:
        from .demo import DemoPipeline, DemoPublisher
        extra = dict(pipeline_factory=DemoPipeline, publisher_factory=DemoPublisher, models=lambda: ["demo-fixture"], demo=True)
        config["video_types_dir"] = str(Path(__file__).resolve().parents[2] / "examples/video_types")
    app = create_app(config, root=root, origin=origin, **extra)
    recovery = app.extensions["store"].recover()
    if args.ack_recovery:
        (root / "RECOVERY_REQUIRED").unlink(missing_ok=True)
        recovery = False
    worker = app.extensions["worker"]
    if not recovery:
        worker.start()
    atexit.register(worker.close)
    atexit.register(app.extensions["login_flow"].close)
    print(f"Stocktalk 0.1.0 API {API_VERSION}: {origin} · data={root} · demo={args.demo}", flush=True)
    from waitress import serve
    import signal
    def shutdown(signum, frame):
        raise KeyboardInterrupt()
    signal.signal(signal.SIGTERM, shutdown)
    try:
        serve(app, host="127.0.0.1", port=args.port, threads=4)
    finally:
        worker.close()
        lock.close()


if __name__ == "__main__":
    main()
