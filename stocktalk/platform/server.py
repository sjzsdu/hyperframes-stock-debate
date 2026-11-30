"""Loopback-only HTTP application shared by browser and desktop viewer."""
from __future__ import annotations

import argparse
import atexit
from copy import deepcopy
import fcntl
import json
import math
from pathlib import Path
import re
import secrets
import subprocess
import sys
import threading
from uuid import uuid4

from flask import Flask, abort, jsonify, render_template, request, send_file, session
from werkzeug.exceptions import HTTPException

from stocktalk.modules.arcs import arcs_for_format
from stocktalk.modules.providers.oneapi import OneAPIClient, OneAPIRequestError, validate_dialogue
from stocktalk.modules.publisher import PLATFORM_LABELS, SauPublisher
from stocktalk.pipeline import load_config
from stocktalk.video_types import TypeCatalog, TypeContractError, bind_type
from .store import Conflict, Store
from .worker import Worker

API_VERSION = 1

# 网关清单混着 embedding / TTS / 生图 / VL 模型，它们的 id 不能拿去跑对话。
# 线上事故：默认选中数组第一个 `chat`，每次生成都 UPSTREAM_TIMEOUT。
# 这里只做确定性排除（不维护会过期的白名单），新对话模型自动可用。
NON_DIALOGUE_MARKERS = ("embedding", "tts", "audio", "image", "vl", "cosyvoice", "rerank")
NON_DIALOGUE_IDS = {"chat"}


def dialogue_models(ids):
    result = []
    for model_id in ids:
        lowered = model_id.lower()
        if model_id in NON_DIALOGUE_IDS or any(marker in lowered for marker in NON_DIALOGUE_MARKERS):
            continue
        result.append(model_id)
    return result


# 生成参数白名单：只暴露已经存在的配置路径。数据真源（require_company_data）、
# 合规声明（compliance_defaults）、供应商与凭据一律不上页面——这些不是偏好，是红线。
# 时长边界还会按视频类型声明（type.yaml）再收紧，防止 UI 发出契约外的任务。
ARC_LABELS = {"auto": "自动（按数据挑）", "mainline": "六层主线", "crack": "裂痕式",
              "customer": "客户视角", "annual": "年报逐条", "peers": "同行对比",
              "deep_dive": "深度拆解"}

PARAM_SPECS = {
    "arc": {"label": "叙事骨架", "kind": "select",
            "help": "决定剧本的推进方式。自动会按本期数据挑最合适的骨架；手动选定后按固定结构写。选项随视频类型变化。"},
    "duration_minutes": {"label": "目标时长（分钟）", "kind": "number",
                         "help": "成片的目标长度，受视频类型契约限制。时长只影响剧本生成，最终成片可能有几十秒偏差。"},
    "max_line_chars": {"label": "单轮字数上限", "kind": "number",
                       "help": "每一轮对白的字数上限。数值越小交锋越快、字幕越短；独白类型建议调大。"},
    "message": {"label": "本期侧重", "kind": "text", "max_length": 2000,
                "help": "写给编剧的选材说明，例如「重点讲毛利率与现金流的背离」。只影响选题角度，不会编造数字。"},
    "canvas": {"label": "画幅", "kind": "select", "choices": [
        ("horizontal", "横版 1920×1080"), ("vertical", "竖版 1080×1920")],
        "help": "横版适合桌面与 B 站，竖版适合抖音/视频号。发布时可再按平台单独覆盖。"},
    "risk_exchange": {"label": "片尾风险提示口播", "kind": "checkbox",
                      "help": "是否在口播里接力念风险提示。关闭只影响口播，画面的合规提示三处仍然保留。"},
    "news_limit": {"label": "资讯条数", "kind": "number",
                   "help": "剧本「资讯拍」引用的真实新闻条数。设为 0 则不插资讯拍，骨架会自动跳过。"},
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
        "actions": ["到「发布渠道」页点开该平台，点「开始登录」", "在弹出的浏览器窗口完成扫码或确认，登录状态变绿后再补发"]},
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
    if name == "max_line_chars":
        return 20, 220
    if name == "news_limit":
        return 0, 20
    return None


def param_specs(video_type, config):
    """把白名单规格 + 当前生效值交给页面，前端据此渲染控件，不硬编码字段。"""
    dialogue = config.get("dialogue", {})
    current = {
        "arc": dialogue.get("arc", "auto"),
        "duration_minutes": max(1, round(dialogue.get("max_duration_seconds", 300) / 60)),
        "max_line_chars": dialogue.get("max_line_chars", 80),
        "message": dialogue.get("message", ""),
        "canvas": config.get("video", {}).get("canvas", "horizontal"),
        "risk_exchange": dialogue.get("risk_exchange", False),
        "news_limit": config.get("stock_data", {}).get("news_limit", 12),
    }
    result = []
    for name, spec in PARAM_SPECS.items():
        item = {"name": name, "label": spec["label"], "kind": spec["kind"], "help": spec["help"]}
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
    unknown = set(params) - set(PARAM_SPECS)
    if unknown:
        raise ValueError("不支持的生成参数：" + "、".join(sorted(unknown)))
    result = {}
    for name, raw in params.items():
        spec = PARAM_SPECS[name]
        kind = spec["kind"]
        if kind == "select":
            if not isinstance(raw, str) or raw not in {value for value, _ in _param_choices(name, video_type)}:
                raise ValueError(f"{name}: 取值不在允许范围内")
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
    """在 bind_type 之后调用：用户显式选择的参数优先于类型默认值。"""
    dialogue = config.setdefault("dialogue", {})
    for name, value in params.items():
        if name == "arc":
            dialogue["arc"] = value
        elif name == "duration_minutes":
            seconds = value * 60
            dialogue.update(min_duration_seconds=seconds, max_duration_seconds=seconds)
            # 独白层有自己的额度，只写顶层会被它盖掉（CLI 的已知坑）。
            dialogue.setdefault("monologue", {}).update(min_duration_seconds=seconds, max_duration_seconds=seconds)
        elif name == "max_line_chars":
            dialogue["max_line_chars"] = value
        elif name == "message":
            dialogue["message"] = value
        elif name == "risk_exchange":
            dialogue["risk_exchange"] = value
        elif name == "canvas":
            config.setdefault("video", {})["canvas"] = value
        elif name == "news_limit":
            config.setdefault("stock_data", {})["news_limit"] = value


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

    @app.get("/api/params")
    def params():
        requested = request.args.get("type_id", "")
        video_type = catalog.get(requested) if requested else next(
            (t for t in catalog.types.values() if t.declaration.get("status") == "enabled"), None)
        if video_type is None:
            raise ValueError("没有可用的视频类型")
        return jsonify(type_id=video_type.id, params=param_specs(video_type, config))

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
        """工作台只有一个账号；旧的 publish.accounts 只在没有单一账号时兜底读取。

        多账号时代已经过去：即使旧配置按平台写了不同名字，也只取唯一值，
        否则一律回落到 default，避免「看起来统一、实际各发各的」。
        """
        publish = config.get("publish", {}) or {}
        raw = requested or publish.get("account")
        if not raw:
            legacy = [str(v) for v in (publish.get("accounts") or {}).values() if v]
            raw = legacy[0] if legacy and len(set(legacy)) == 1 else None
        name = str(raw or "default")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name):
            raise ValueError("统一账号名只能包含字母、数字、下划线和连字符")
        return name

    def publisher_config(account):
        """发布器仍按平台读 accounts；把统一账号写进每个平台，保持 CLI 行为不变。"""
        cfg = deepcopy(config)
        publish = cfg.setdefault("publish", {})
        publish["account"] = account
        publish["accounts"] = {p: account for p in PLATFORM_LABELS}
        return cfg

    def cookie_accounts():
        """所有启用平台都有 cookie 的账号名；空集合表示 cookie 目录还不存在。"""
        publish = config.get("publish", {}) or {}
        enabled = publish.get("platforms") or list(PLATFORM_LABELS)
        cookie_dir = Path(publish.get("sau_dir") or (Path.home() / ".local/share/stocktalk/sau")) / "cookies"
        if not cookie_dir.is_dir():
            return set()
        per_platform = []
        for platform in enabled:
            names = {path.stem[len(platform) + 1:] for path in cookie_dir.glob(f"{platform}_*.json")
                     if path.stem.startswith(platform + "_") and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", path.stem[len(platform) + 1:])}
            per_platform.append(names)
        return set.intersection(*per_platform) if per_platform else set()

    def account_options(account):
        """统一账号候选：当前账号 + 所有已启用平台都已有 cookie 的账号。"""
        options = [account]
        for name in sorted(cookie_accounts()):
            if name not in options:
                options.append(name)
        return options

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
            elif result.get("timed_out"):
                state, message = "unknown", "探活超时（不等于失效），请重试"
            elif result.get("ok"):
                state, message = "ready", "已登录，可发布"
            elif result.get("checked_at"):
                state, message = "action_required", "需要重新登录"
            else:
                state, message = "unchecked", "尚未探活"
            suffix = f" --account {account}" if account != "default" else ""
            platforms.append({
                "id": platform, "label": label, "state": state,
                "message": result.get("detail") or message,
                "checked_at": result.get("checked_at"),
                "login_command": f"sau {platform} login" + suffix,
                "next_action": {
                    "unavailable": "服务端未安装发布工具（SAU），网页无法发起登录；需在部署环境安装后再复核",
                    "action_required": "点「开始登录」，在服务端弹出的浏览器窗口里扫码或确认即可，无需接触主机",
                    "unknown": "探活超时不等于登录失效，点「检查登录状态」复核",
                    "unchecked": "点「检查登录状态」做一次探活",
                    "ready": "无需操作，可以发布",
                }[state],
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
        return jsonify(tool_ready=True, account=account,
                       platforms={p: {"ok": bool(r["ok"]), "code": "READY" if r["ok"] else "LOCAL_ACTION_REQUIRED",
                                      "message": "可发布" if r["ok"] else "需要登录：点开渠道卡片，用「开始登录」在浏览器窗口完成扫码"}
                                  for p, r in checks.items()})

    LOGIN_TIMEOUT_SECONDS = 300.0

    @app.post("/api/publish/login")
    def publish_login():
        """网页一键登录：服务端代为执行 ``sau <platform> login``。

        Web 用户接触不到服务主机，向导里不再提供要手动敲的命令——
        登录由服务进程发起，浏览器窗口开在服务端（本机部署即弹在用户面前），
        用户只负责扫码或确认。非 default 账号必须显式带 --account，
        否则 sau 会把登录写进 default，切换了也白切。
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
        lock = app.extensions.setdefault("login_lock", threading.Lock())
        if not lock.acquire(blocking=False):
            raise Conflict("已有登录流程正在进行，请等它结束后再试")
        try:
            command = [sau, platform, "login", "--account", account]
            try:
                completed = subprocess.run(
                    command, cwd=getattr(publisher, "workdir", None) or Path.cwd(),
                    text=True, encoding="utf-8", errors="replace",
                    # stdin 置空：sau 拿不到 tty 会改走 verify_code.txt 路径，
                    # 不会卡在自己的 input() 上等一个没人看的提示符。
                    stdin=subprocess.DEVNULL, capture_output=True,
                    timeout=LOGIN_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                return jsonify(tool_ready=True, ok=False, account=account,
                               message=f"登录超时（{LOGIN_TIMEOUT_SECONDS:g}s 未完成）——"
                                       "浏览器窗口可能仍在等待扫码，请关闭后重试")
            except (OSError, subprocess.SubprocessError) as exc:
                return jsonify(tool_ready=True, ok=False, account=account,
                               message=f"登录进程启动失败：{exc}")
            ok = completed.returncode == 0
            if ok:
                # 登录态变了，该平台旧探活结论作废；前端成功后会立即重新预检。
                app.extensions.get("probe", {}).pop(platform, None)
            detail = ((completed.stdout or "") + (completed.stderr or "")).strip()
            return jsonify(tool_ready=True, ok=ok, account=account,
                           detail=detail[-300:] or ("登录成功" if ok else "登录未成功"),
                           message="登录成功" if ok else "登录未成功，请重试或查看详情")
        finally:
            lock.release()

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
        logged_in = cookie_accounts()
        if logged_in and account not in logged_in:
            raise ValueError("该账户还没有全部渠道的已登录 cookie，请先在服务主机逐平台登录")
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
