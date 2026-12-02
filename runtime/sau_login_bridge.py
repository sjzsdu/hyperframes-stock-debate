#!/usr/bin/env python3
"""把 SAU 登录过程翻译成逐行 JSON 事件，供工作台网页读取二维码/验证码状态。

由服务进程用 SAU 自身的 venv python 启动，并设置 PYTHONPATH=<sau_dir>：

    <sau_dir>/.venv/bin/python runtime/sau_login_bridge.py \
        --platform douyin --account default --circuit-dir <sau_dir> --headless

stdout 只写事件（{"event": ...}），SAU 的终端二维码与日志重定向到 stderr，
避免 ASCII 二维码混进事件流。`--circuit-dir` 是 SAU 运行时根目录：
cookies/ 与 verify_code.txt 都在这里（conf.BASE_DIR 也指向它）。
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import select
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
from urllib.parse import urlsplit

# The SAU venv does not install stocktalk. The bridge ships beside the app's
# source tree, and this shared helper has no third-party imports.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from stocktalk.modules.publish_diagnostics import diagnostic_summary

# 在 redirect_stdout 之前捕获，保证事件始终写到真正的 stdout。
EVENT_STREAM = sys.stdout
_EVENT_LOCK = threading.Lock()
_QR_PATHS: set[Path] = set()
_CODE_FILE: Path | None = None
_ACTION_FILE: Path | None = None
_MAX_DETAIL = 600
# 活页面画面：只在内容变化且距上一张超过 VIEW_MIN_INTERVAL 时回传，避免每轮刷屏。
_VIEW_HASH = ""
_VIEW_AT = 0.0
VIEW_MIN_INTERVAL = 4.0
VIEW_MAX_BYTES = 700_000

# 这些平台的 setup/cookie_gen 支持 qrcode_callback；其余平台走 cookies 目录轮询。
CALLBACK_PLATFORMS = frozenset({
    "douyin", "kuaishou", "tencent", "xiaohongshu",
    "baijiahao", "alipay", "weibo", "hupu",
})


def emit(event: str, **payload: Any) -> None:
    line = json.dumps({"event": event, **payload}, ensure_ascii=False, default=str)
    with _EVENT_LOCK:
        EVENT_STREAM.write(line + "\n")
        EVENT_STREAM.flush()


def _detail(value: Any, fallback: str) -> str:
    text = str(value or "").strip()
    return diagnostic_summary(text or fallback, _MAX_DETAIL)


def qrcode_callback(payload: dict) -> None:
    """SAU 各 uploader 的统一回调：payload = {image_path, image_data_url}。"""
    if not isinstance(payload, dict):
        return
    raw_path = str(payload.get("image_path") or "")
    data_url = str(payload.get("image_data_url") or "")
    if raw_path:
        path = Path(raw_path)
        _QR_PATHS.add(path)
        emit("qrcode", path=raw_path, image_data_url=data_url)
    elif data_url:
        emit("qrcode", path="", image_data_url=data_url)


def watch_cookie_qrcodes(cookies: Path, pattern: str, stop: threading.Event) -> None:
    """无 callback 的平台兜底：盯住 cookies 目录里最新的二维码 png。"""
    seen: set[Path] = set()
    while not stop.is_set():
        try:
            for path in sorted(cookies.glob(pattern)):
                if path in seen or not path.is_file():
                    continue
                seen.add(path)
                _QR_PATHS.add(path)
                emit("qrcode", path=str(path))
        except OSError:
            pass
        stop.wait(0.5)


def _read_code() -> str:
    if _CODE_FILE is None:
        return ""
    try:
        return _CODE_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _clear_code() -> None:
    if _CODE_FILE is None:
        return
    try:
        _CODE_FILE.unlink()
    except OSError:
        pass


def _read_action() -> dict:
    """网页发来的单条指令（刷新二维码 / 在活页面上点坐标）；读到即消费。"""
    if _ACTION_FILE is None:
        return {}
    try:
        raw = _ACTION_FILE.read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        _ACTION_FILE.unlink()
    except OSError:
        pass
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def _action_coords(action: dict) -> tuple[float, float] | None:
    """坐标只接受合理范围内的有限数，拒绝把网页输入直接喂给鼠标事件。"""
    try:
        x, y = float(action["x"]), float(action["y"])
    except (KeyError, TypeError, ValueError):
        return None
    if not (0 <= x <= 4000 and 0 <= y <= 4000):
        return None
    return x, y


async def _emit_page_view(page: Any, *, force: bool = False) -> None:
    """把服务端那个活页面的当前画面回传给网页。

    网页只显示二维码 PNG 时，用户看不到「二维码已失效 / 请点确认 / 滑块」，
    扫码后遇到风控只能干等到超时。这里用 JPEG 缩图把活页面带上去，
    配合 login_action.json 的点击指令，网页就能接住页面内的交互。
    """
    global _VIEW_HASH, _VIEW_AT
    now = time.monotonic()
    if not force and now - _VIEW_AT < VIEW_MIN_INTERVAL:
        return
    try:
        data = await page.screenshot(type="jpeg", quality=45)
    except Exception:
        return
    _VIEW_AT = now
    if not data or len(data) > VIEW_MAX_BYTES:
        return
    digest = hashlib.sha1(data).hexdigest()
    if digest == _VIEW_HASH:
        return
    _VIEW_HASH = digest
    emit("page_view", image_data_url="data:image/jpeg;base64," +
         base64.b64encode(data).decode("ascii"))


def _login_max_checks(timeout_seconds: float, poll_interval: int = 3,
                      setup_reserve: float = 12.0, guard: float = 25.0) -> int:
    """桥脚本必须比服务端 watchdog 早收尾，否则带诊断的 timeout 事件永远发不出来。

    原实现里 SAU 自己要等 100×3s=300s，加上抓二维码约 10s，而服务端 300s
    就 SIGKILL —— 用户只看到空泛的「登录超时」，拿不到「最后页面 / 风控」提示。
    """
    budget = max(float(poll_interval), float(timeout_seconds) - guard - setup_reserve)
    return max(1, int(budget // poll_interval))


def _cleanup_qrcodes() -> None:
    """登录结束即删临时二维码；cookie json 是账号资产，绝不在这里删。"""
    try:
        from utils.login_qrcode import remove_qrcode_file
    except Exception:
        remove_qrcode_file = None
    for path in list(_QR_PATHS):
        try:
            if remove_qrcode_file is not None:
                remove_qrcode_file(path)
            elif path.exists():
                path.unlink()
        except OSError:
            pass
        _QR_PATHS.discard(path)


async def _submit_douyin_code(page: Any, code: str) -> None:
    """把网页提交的短信验证码填进抖音的安全验证组件。"""
    field = page.locator(
        'input[placeholder*="验证码"], input[type="tel"], '
        'input[placeholder*="短信"], input[placeholder*="手机号"]').first
    await field.click()
    await field.fill(code)
    verify = page.locator('div.uc-ui-verify_sms-verify_button:has-text("验证")').first
    if await verify.count() and await verify.is_visible():
        try:
            await verify.click(force=True)
        except Exception:
            await page.eval_on_selector('div.uc-ui-verify_sms-verify_button',
                                        'el => el.click()')
    else:
        await page.keyboard.press("Enter")
    _clear_code()


async def _wait_douyin_with_code(page: Any, account_file: str, qrcode_info: dict,
                                 qrcode_callback: Any = None, poll_interval: int = 3,
                                 max_checks: int = 100, context: Any = None) -> dict:
    """SAU 的抖音登录等待循环 + 网页短信验证码分支。

    SAU 原版检测到短信验证只打印「请在弹出的浏览器里手动输入」；服务端无显示环境，
    所以这里补上读取 verify_code.txt 并代填的逻辑，其余判定全部复用 SAU 的辅助函数。
    """
    from uploader.douyin_uploader import main as douyin

    qrcode_path = Path(qrcode_info.get("image_path") or "") or None
    original_url = page.url
    saw_2fa = False
    refreshes = 0
    for _ in range(max_checks):
        # 网页指令优先：刷新二维码、在活页面上点坐标（确认登录 / 风控 / 失效提示）。
        action = _read_action()
        if action.get("type") == "refresh":
            try:
                qrcode_info = await douyin._save_douyin_qrcode(
                    page, account_file, qrcode_path, qrcode_callback=qrcode_callback)
                qrcode_path = Path(qrcode_info.get("image_path") or "") or None
                refreshes += 1
                emit("status", detail="二维码已刷新，请用 App 重新扫描")
            except Exception as exc:
                emit("status", detail=f"刷新二维码失败：{exc}")
        elif action.get("type") == "click":
            coords = _action_coords(action)
            if coords is not None:
                try:
                    await page.mouse.click(*coords)
                except Exception as exc:
                    emit("status", detail=f"页面点击失败：{exc}")
        await _emit_page_view(page)
        if context is not None:
            try:
                cookies = await context.cookies()
                if any(c.get("name") == "sessionid" and c.get("value") for c in cookies):
                    return douyin._build_login_result(True, "success", "抖音扫码登录成功",
                                                      account_file, qrcode_info, page.url)
            except Exception:
                pass
        if await douyin._is_douyin_login_completed(page):
            return douyin._build_login_result(True, "success", "抖音扫码登录成功",
                                              account_file, qrcode_info, page.url)
        if page.url != original_url:
            sms_input = page.locator(
                'input[placeholder*="验证码"], input[type="tel"], '
                'input[placeholder*="短信"], input[placeholder*="手机号"]')
            if await sms_input.count() > 0:
                try:
                    visible = await sms_input.first.is_visible()
                except Exception:
                    visible = False
                if visible:
                    if not saw_2fa:
                        emit("awaiting_code", detail="抖音要求短信二次验证，请输入收到的验证码")
                        saw_2fa = True
                    code = _read_code()
                    if code:
                        try:
                            await _submit_douyin_code(page, code)
                        except Exception as exc:
                            emit("failed", detail=f"提交短信验证码失败：{exc}")
        try:
            expired = page.get_by_text("二维码失效", exact=True).locator("..").first
            if await expired.count() and await expired.is_visible():
                await expired.click()
                await asyncio.sleep(1)
                qrcode_info = await douyin._save_douyin_qrcode(
                    page, account_file, qrcode_path, qrcode_callback=qrcode_callback)
                qrcode_path = Path(qrcode_info.get("image_path") or "") or None
        except Exception:
            pass
        await asyncio.sleep(poll_interval)
    waited = max_checks * poll_interval
    return douyin._build_login_result(
        False, "timeout",
        f"等待扫码登录超时（约 {waited // 60} 分钟，期间刷新二维码 {refreshes} 次）。"
        f"若手机已点「确认登录」仍超时，多半触发了风控：请在网页的浏览器画面里按提示点一下，"
        f"或点「刷新二维码」重来。最后页面：{page.url}",
        account_file, qrcode_info, page.url)


async def _ks_observe(get_page: Any, stop: asyncio.Event) -> None:
    """快手扫码等待期间的活页面：回传画面 + 消费网页的点击/刷新指令。

    SAU 的 get_ks_cookie 把等待循环内联在模块里，桥脚本拿不到 page；这里借
    _save_ks_qrcode 钩子取到 page，其余登录状态判定仍由 SAU 自己负责，不复制
    一份状态机（也避免与它的二维码刷新逻辑打架）。
    """
    while not stop.is_set():
        page = get_page()
        if page is not None:
            action = _read_action()
            if action.get("type") == "click":
                coords = _action_coords(action)
                if coords is not None:
                    try:
                        await page.mouse.click(*coords)
                        emit("status", detail=f"已在页面点击 {coords[0]:.0f},{coords[1]:.0f}")
                    except Exception as exc:
                        emit("status", detail=f"页面点击失败：{exc}")
            elif action.get("type") == "refresh":
                try:
                    refresh = page.locator("p.qrcode-refresh").first
                    if await refresh.count():
                        await refresh.click()
                    else:
                        await page.reload()
                    emit("status", detail="已刷新快手登录二维码，请用 App 重新扫描")
                except Exception as exc:
                    emit("status", detail=f"刷新二维码失败：{exc}")
            await _emit_page_view(page)
        # 二维码还没生成时快轮询，page 一出现就立刻回传第一帧；之后按 2s 节流。
        try:
            await asyncio.wait_for(stop.wait(), timeout=2.0 if page is not None else 0.25)
        except asyncio.TimeoutError:
            pass


async def _kuaishou_login(kuaishou: Any, account_file: str, headless: bool,
                          timeout_seconds: float, qrcode_callback: Any) -> dict:
    """快手登录：绕过 ks_setup 硬编码的 300s 轮询，并给网页接上活页面。

    ks_setup 内部调 get_ks_cookie 时不传 max_checks，默认 100×3s=300s，正好
    撞上 LoginFlow 的 300s watchdog —— 桥脚本带诊断的 timeout 事件永远发不出
    来（抖音那次已修过同一处，快手漏了）。这里直接调 get_ks_cookie 并传预算；
    同时把扫码后的页面状态（「已扫描，请在手机上确认」/ 风控 / 短信验证）回传，
    否则网页只有一张静态二维码，用户扫完只能干等，看起来就是「扫了没用」。
    """
    if Path(account_file).is_file() and await kuaishou.cookie_auth(account_file):
        return kuaishou._build_login_result(
            True, "cookie_valid", "cookie有效", account_file)

    holder: dict[str, Any] = {}
    original_save = kuaishou._save_ks_qrcode

    async def save_with_view(page: Any, path: str, previous: Any = None,
                             callback: Any = None) -> dict:
        info = await original_save(page, path, previous, callback)
        holder["page"] = page
        return info

    stop = asyncio.Event()
    observer = asyncio.create_task(_ks_observe(lambda: holder.get("page"), stop))
    kuaishou._save_ks_qrcode = save_with_view
    try:
        result = await kuaishou.get_ks_cookie(
            account_file, qrcode_callback=qrcode_callback, headless=headless,
            max_checks=_login_max_checks(timeout_seconds))
    finally:
        kuaishou._save_ks_qrcode = original_save
        stop.set()
        observer.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await observer

    if isinstance(result, dict) and result.get("status") == "timeout":
        page = holder.get("page")
        url, hint = "", ""
        if page is not None:
            try:
                url = str(page.url or "")
                hint = " ".join((await page.locator("body").inner_text()).split())[:160]
            except Exception:
                pass
        result["message"] = (
            f"{result.get('message') or '等待快手扫码登录超时'}；"
            f"最后页面：{url or '未知'}；页面提示：{hint or '未取到'}。"
            "若手机已点「确认登录」仍超时，多半是页面停在中间态或触发了风控："
            "请在网页的浏览器画面里按提示操作，或点「刷新二维码」重来。")
    return result


async def _tencent_observe(page: Any, tencent: Any, account_file: str,
                           callback: Any, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            action = _read_action()
            if action.get('type') == 'click':
                coords = _action_coords(action)
                if coords is not None:
                    await page.mouse.click(*coords)
            elif action.get('type') == 'refresh':
                await tencent._refresh_tencent_qrcode(page)
                await tencent._save_tencent_qrcode(page, account_file, qrcode_callback=callback)
            await _emit_page_view(page)
        except Exception as exc:
            emit('status', detail=_detail(exc, '视频号页面操作失败'))
        try:
            await asyncio.wait_for(stop.wait(), timeout=2)
        except asyncio.TimeoutError:
            pass


async def _tencent_scan_feedback(tencent: Any, page: Any, context: Any,
                                 account_file: str, original_completed: Any,
                                 progress: dict[str, Any]) -> bool:
    def notify(key: str, detail: str) -> None:
        if progress.get('state') != key:
            progress.update(state=key, detail=detail)
            emit('status', detail=detail)

    scanned, confirmed, needs_action = False, False, False
    for target in [page, *getattr(page, 'frames', [])]:
        try:
            scanned |= await asyncio.wait_for(tencent._is_tencent_qrcode_scanned(target), timeout=2)
            text = await target.locator('body').inner_text(timeout=700)
            lines = {line.strip() for line in text.splitlines() if line.strip()}
            scanned |= bool(lines & {'扫描成功', '扫码成功', '已扫描', '已扫码', '请在手机上确认登录'})
            confirmed |= bool(lines & {'登录成功', '已确认登录'})
            needs_action |= any(hint in text for hint in ('选择视频号', '选择账号', '安全验证', '短信验证'))
        except Exception:
            continue  # a detached iframe must not abort an otherwise live login
    scanned = scanned or bool(progress.get('scanned'))
    confirmed = confirmed or bool(progress.get('confirmed'))
    progress.update(scanned=scanned, confirmed=confirmed)
    try:
        complete = await asyncio.wait_for(original_completed(page), timeout=3)
    except Exception:
        complete = False
    url = urlsplit(str(page.url))
    platform_page = (url.hostname == 'channels.weixin.qq.com'
                     and url.path.startswith('/platform') and 'login' not in url.path.lower())
    if complete or platform_page or confirmed:
        now = time.monotonic()
        if now - progress.get('probe_at', float('-inf')) >= 15:
            progress['probe_at'] = now
            notify('checking', '检测到登录页面变化，正在复核视频号登录态…')
            snapshot = None
            try:
                # Verify a private snapshot first: redirects/QR disappearance
                # alone must never replace the operator's existing credentials.
                with tempfile.NamedTemporaryFile(prefix='.tencent-probe-', suffix='.json',
                                                  dir=Path(account_file).parent, delete=False) as handle:
                    snapshot = Path(handle.name)
                await context.storage_state(path=str(snapshot))
                if await asyncio.wait_for(tencent.cookie_auth(str(snapshot)), timeout=15):
                    progress['verified'] = True
                    return True
                notify('unverified', '页面已变化，但登录态复核尚未通过；请查看浏览器画面是否还有确认或账号选择。')
            except Exception as exc:
                notify('probe_error', f'登录态复核暂未完成（{type(exc).__name__}），正在等待平台响应。')
            finally:
                if snapshot is not None:
                    snapshot.unlink(missing_ok=True)
        return False
    if needs_action:
        notify('action', '视频号页面需要账号选择或安全验证，请按浏览器画面提示操作。')
    elif scanned:
        notify('scanned', '已扫描二维码，请在手机微信上确认登录；网页会继续复核。')
    elif not scanned:
        notify('waiting', '正在等待微信扫码；扫码后请在手机上确认登录。')
    return False


async def _tencent_login(tencent: Any, account_file: str, headless: bool,
                         timeout_seconds: float, callback: Any) -> dict:
    """Do not enter a scan wait unless a QR image has actually reached the web UI.

    The vendor's cookie_gen catches QR extraction errors and then waits five
    minutes for an invisible scan. Its quick-login probe also delays headless
    servers, where no desktop WeChat client is available.
    """
    if Path(account_file).is_file():
        try:
            if await asyncio.wait_for(tencent.cookie_auth(account_file), timeout=10):
                return tencent._build_login_result(True, 'cookie_valid', 'cookie有效', account_file)
        except asyncio.TimeoutError:
            return tencent._build_login_result(
                False, 'timeout', '现有视频号登录态复核超时，状态未知；未覆盖 cookie，请复核', account_file)

    started = time.monotonic()
    emit('status', detail='正在启动视频号浏览器并加载登录页…')
    async with tencent.async_playwright() as driver:
        browser = await driver.chromium.launch(**tencent._build_launch_kwargs(headless=headless))
        context = None
        stop = asyncio.Event()
        observer = None
        original_completed = getattr(tencent, '_is_tencent_login_completed', None)
        progress: dict[str, Any] = {}
        def feedback_callback(payload: dict) -> Any:
            progress.clear()  # a refreshed QR starts a new scan/confirmation cycle
            return callback(payload)
        try:
            context = await browser.new_context()
            page = await context.new_page()
            await page.goto(tencent.TENCENT_LOGIN_URL, wait_until='domcontentloaded', timeout=30000)
            await asyncio.wait_for(_emit_page_view(page, force=True), timeout=5)
            observer = asyncio.create_task(_tencent_observe(page, tencent, account_file, feedback_callback, stop))
            if not headless and sys.platform == 'darwin' and await tencent._try_tencent_quick_login(page):
                result = tencent._build_login_result(True, 'success', '视频号快捷登录成功', account_file)
            else:
                emit('status', detail='视频号登录页已打开，正在提取微信二维码…')
                try:
                    info = await asyncio.wait_for(tencent._save_tencent_qrcode(
                        page, account_file, qrcode_callback=feedback_callback), timeout=20)
                    if not info or not (info.get('image_path') or info.get('image_data_url')):
                        raise RuntimeError('平台未返回二维码图片')
                except Exception as exc:
                    return tencent._build_login_result(
                        False, 'failed', f'视频号二维码提取失败：{type(exc).__name__}: {exc}；'
                        f'请检查网页中的浏览器画面与服务端网络。最后页面：{page.url}', account_file)
                remaining = max(1.0, timeout_seconds - (time.monotonic() - started) - 15)
                if original_completed is not None:
                    async def completed_with_feedback(current_page: Any) -> bool:
                        return await _tencent_scan_feedback(
                            tencent, current_page, context, account_file, original_completed, progress)
                    tencent._is_tencent_login_completed = completed_with_feedback
                result = await asyncio.wait_for(tencent._wait_for_tencent_login(
                    page, account_file, info, qrcode_callback=feedback_callback,
                    max_checks=_login_max_checks(remaining)), timeout=remaining)
                if result.get('status') == 'timeout':
                    result['message'] = ('视频号扫码等待超时；最后阶段：' +
                                         progress.get('detail', '尚未检测到可验证的登录态') +
                                         '；请查看浏览器画面，未把跳转或扫码直接认定为成功。')
            if result.get('success'):
                await context.storage_state(path=account_file)
                if not progress.get('verified') and not await asyncio.wait_for(
                        tencent.cookie_auth(account_file), timeout=10):
                    return tencent._build_login_result(
                        False, 'cookie_invalid', '视频号扫码完成，但新会话复核未通过', account_file)
            return result
        except asyncio.TimeoutError:
            return tencent._build_login_result(
                False, 'timeout', '视频号登录阶段超时；请检查浏览器画面和服务端网络后重试', account_file)
        finally:
            if original_completed is not None:
                tencent._is_tencent_login_completed = original_completed
            stop.set()
            if observer is not None:
                observer.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await observer
            try:
                if context is not None:
                    await context.close()
            finally:
                await browser.close()


# ── B站：biliup 只认真实 TTY，且登录前还要在 TUI 菜单里选「扫码登录」 ──────
# 实测（2026-11-30，macOS biliup）：`biliup -u <cookie> login` 先打印
#   ? 选择一种登录方式 › 账号密码 / ❯ 短信登录 / 扫码登录 / 浏览器登录 / ...
# 默认停在「短信登录」，必须主动发一次下箭头 + 回车才会走扫码分支，然后才把
# 二维码写到当前工作目录的 ./qrcode.png（不是 cookies/ 下那套命名）。
BILIBILI_QR_NAME = "qrcode.png"
BILIBILI_MENU_TIMEOUT = 60.0
BILIBILI_POLL_INTERVAL = 0.4
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")


def _biliup_binary() -> Path:
    """biliup 不在 sau_dir 里，路径交给 SAU 运行时模块解析；测试可覆盖本函数。"""
    from uploader.bilibili_uploader.runtime import ensure_biliup_binary
    return Path(ensure_biliup_binary(force_check=False))


def _strip_ansi(raw: bytes) -> str:
    return _ANSI_RE.sub("", raw.decode("utf-8", errors="replace")).replace("\r", "\n")


def _readable_tail(raw: bytes, limit: int = 300) -> str:
    """PTY 里全是 ANSI 重绘和 ASCII 二维码方块；失败时只留可读文字做 detail。"""
    lines = []
    for line in _strip_ansi(raw).splitlines():
        line = line.strip()
        if not line or len(line) > 200 or set(line) <= set("█▀▄ "):
            continue
        lines.append(line)
    return " / ".join(lines[-8:])[-limit:]


def _bilibili_menu_steps(text: str) -> int | None:
    """算「从当前高亮项到扫码登录还差几下方向键」；菜单不完整时不猜。

    PTY 输出会把每个菜单项之间塞一个空行（\\r\\n 重绘），必须先丢掉空行再数
    行号，否则「短信登录 → 扫码登录」会被算成 2 步，误选到「浏览器登录」。
    """
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    scan = None
    for index in range(len(lines) - 1, -1, -1):
        line = lines[index]
        if "✔" in line or "选择一种登录方式" in line:
            continue
        if "扫码登录" in line:
            scan = index
            break
    if scan is None:
        return None
    current = None
    for index in range(len(lines) - 1, -1, -1):
        if "❯" in lines[index]:
            current = index
            break
    if current is None:
        return None
    return max(-6, min(6, scan - current))


def _bilibili_login(account_file: Path, root: Path) -> dict:
    """在桥进程内部给 biliup 造 PTY，自动选扫码登录，把 qrcode.png 回传网页。

    服务端是用 stdin=DEVNULL / stdout=PIPE 拉起桥脚本的，所以 TTY 只能在这里
    为 biliup 子进程单独创建。子进程**不要** start_new_session：留在桥脚本进程组里，
    服务端 watchdog 的 killpg 才能把它一起带走，避免留下等扫码的孤儿进程。
    """
    try:
        import pty
    except ImportError:
        return {"success": False,
                "message": "当前系统没有 pty，无法网页登录 B站；请在服务主机终端执行 sau bilibili login --account <账号>"}
    try:
        emit("status", detail="正在准备 B站登录工具（首次使用可能需要下载）…")
        binary = _biliup_binary()
    except Exception as exc:
        return {"success": False,
                "message": f"biliup 不可用：{exc}；请在服务主机安装后复核"}
    qr = root / BILIBILI_QR_NAME
    try:
        qr.unlink()  # 清掉上一次残留，别把旧图当成新二维码
    except OSError:
        pass
    try:
        master, slave = pty.openpty()
        import fcntl
        import struct
        import termios
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack('HHHH', 30, 100, 0, 0))
        env = dict(os.environ)
        if env.get('TERM', '') in ('', 'dumb'):
            env['TERM'] = 'xterm-256color'
        proc = subprocess.Popen(
            [str(binary), "-u", str(account_file), "login"],
            stdin=slave, stdout=slave, stderr=slave,
            cwd=str(root), close_fds=True, env=env)
    except OSError as exc:
        return {"success": False, "message": f"启动 biliup 失败：{exc}"}
    os.close(slave)

    chunks: list[bytes] = []
    chunks_lock = threading.Lock()

    def reader() -> None:
        while True:
            try:
                ready, _, _ = select.select([master], [], [], 0.5)
                if not ready:
                    continue
                data = os.read(master, 65536)
                if not data:
                    return
                # A PTY is not a terminal emulator: console/dialoguer may ask
                # for the cursor position before it will render its menu.
                if b'\x1b[6n' in data:
                    os.write(master, b'\x1b[1;1R')
                with chunks_lock:
                    chunks.append(data)
            except OSError:
                return  # master 关闭 / PTY EIO，正常收尾

    watcher = threading.Thread(target=reader, name="biliup-pty-reader", daemon=True)
    watcher.start()
    chose_menu = False
    qr_stamp: tuple[int, int] | None = None
    qr_seen = False
    started = time.monotonic()
    try:
        while proc.poll() is None:
            with chunks_lock:
                raw = b"".join(chunks)
            clean = _strip_ansi(raw)
            # 等菜单整块渲染完再算步数，别拿半截输出按错方向键。
            steps = _bilibili_menu_steps(clean)
            if not chose_menu and steps is not None:
                keys = (b"\x1b[B" * steps if steps >= 0 else b"\x1b[A" * (-steps)) + b"\r"
                try:
                    os.write(master, keys)
                    chose_menu = True
                    emit("status", detail="已选择 B站扫码登录，正在请求二维码…")
                except OSError:
                    pass
            # 菜单顺序若随 biliup 版本变化，确认行会暴露选错的方式；早失败比让用户干等 5 分钟好。
            if chose_menu and not qr_seen and "✔" in clean:
                confirmed = clean.rsplit("✔", 1)[-1][:120]
                if "扫码登录" not in confirmed:
                    return {"success": False,
                            "message": "biliup 自动选中了其它登录方式（菜单顺序可能已变化）；"
                                       "请在服务主机终端执行 sau bilibili login --account <账号>，手动选「扫码登录」"}
            if qr.is_file():
                try:
                    stamp = (qr.stat().st_mtime_ns, qr.stat().st_size)
                except OSError:
                    stamp = None
                if stamp and stamp != qr_stamp:
                    qr_stamp = stamp
                    qr_seen = True
                    _QR_PATHS.add(qr)
                    emit("qrcode", path=str(qr))
            if not qr_seen and time.monotonic() - started > BILIBILI_MENU_TIMEOUT:
                return {"success": False,
                        "message": "biliup 未生成二维码（登录菜单或请求未完成）；"
                                   f"最后输出：{_readable_tail(raw) or '无输出'}；"
                                   "请在服务主机终端执行 sau bilibili login --account <账号>，手动选「扫码登录」"}
            time.sleep(BILIBILI_POLL_INTERVAL)
        code = proc.wait(timeout=5)
    except Exception as exc:
        return {"success": False,
                "message": f"B站登录进程异常：{type(exc).__name__}: {exc}"}
    finally:
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            os.close(master)
        except OSError:
            pass
        watcher.join(timeout=1)
    with chunks_lock:
        raw = b"".join(chunks)
    tail = _readable_tail(raw)
    ok = code == 0
    cookie_note = "已写入 cookie" if account_file.is_file() else "未发现 cookie 文件"
    detail = f"B站扫码登录{'成功' if ok else '未成功'}（biliup code={code}，{cookie_note}）"
    if tail and not ok:
        detail += f"；{tail}"
    return {"success": ok, "message": detail}


async def _login(platform: str, account: str, circuit_dir: str, headless: bool,
                 timeout_seconds: float = 300.0) -> int:
    root = Path(circuit_dir).expanduser().resolve()
    cookies = root / "cookies"
    cookies.mkdir(parents=True, exist_ok=True)
    global _CODE_FILE, _ACTION_FILE, _VIEW_HASH, _VIEW_AT
    _CODE_FILE = root / "verify_code.txt"
    _ACTION_FILE = root / "login_action.json"
    _VIEW_HASH, _VIEW_AT = "", 0.0
    # 上一轮遗留的指令不能带进新会话（例如旧的「刷新」会打到刚生成的二维码上）。
    for stale in (_ACTION_FILE, _CODE_FILE):
        try:
            stale.unlink()
        except OSError:
            pass
    account_file = cookies / f"{platform}_{account}.json"

    stop = threading.Event()
    watcher = None
    # B站的二维码落在 root/qrcode.png，不走 cookies/ 下那套 *_login_qrcode_*.png。
    if platform not in CALLBACK_PLATFORMS and platform != "bilibili":
        watcher = threading.Thread(
            target=watch_cookie_qrcodes,
            args=(cookies, f"{platform}_{account}_*login_qrcode_*.png", stop),
            daemon=True, name="sau-qrcode-watcher")
        watcher.start()

    try:
        if platform == "bilibili":
            result = await asyncio.to_thread(_bilibili_login, account_file, root)
        elif platform == "douyin":
            from uploader.douyin_uploader import main as douyin
            douyin._wait_for_douyin_login = _wait_douyin_with_code
            result = await douyin.douyin_cookie_gen(
                str(account_file), qrcode_callback=qrcode_callback, headless=headless,
                max_checks=_login_max_checks(timeout_seconds))
        elif platform == "kuaishou":
            from uploader.ks_uploader import main as kuaishou
            result = await _kuaishou_login(
                kuaishou, str(account_file), headless, timeout_seconds,
                qrcode_callback)
        elif platform == "tencent":
            from uploader.tencent_uploader import main as tencent
            result = await _tencent_login(
                tencent, str(account_file), headless, timeout_seconds, qrcode_callback)
        elif platform == "xiaohongshu":
            from uploader.xiaohongshu_uploader import main as xhs
            result = await xhs.xiaohongshu_setup(
                str(account_file), handle=True, return_detail=True,
                qrcode_callback=qrcode_callback, headless=headless)
        elif platform == "baijiahao":
            from uploader.baijiahao_uploader import main as baijiahao
            result = await baijiahao.baijiahao_setup(
                str(account_file), handle=True, return_detail=True,
                qrcode_callback=qrcode_callback, headless=headless)
        elif platform == "alipay":
            from uploader.alipay_uploader import main as alipay
            result = await alipay.alipay_setup(
                str(account_file), handle=True, return_detail=True,
                qrcode_callback=qrcode_callback, headless=headless)
        elif platform == "weibo":
            from uploader.weibo_uploader import main as weibo
            result = await weibo.weibo_setup(
                str(account_file), handle=True, return_detail=True,
                qrcode_callback=qrcode_callback, headless=headless)
        elif platform == "hupu":
            from uploader.hupu_uploader import main as hupu
            result = await hupu.hupu_setup(
                str(account_file), handle=True, return_detail=True,
                qrcode_callback=qrcode_callback, headless=headless)
        else:
            emit("failed", detail=f"暂不支持网页扫码登录的平台：{platform}")
            return 1

        status = str(result.get("status") or "") if isinstance(result, dict) else ""
        ok = bool(result.get("success") or status in {"success", "cookie_valid"}) \
            if isinstance(result, dict) else bool(result)
        detail = _detail(result.get("message") if isinstance(result, dict) else "",
                         "登录成功" if ok else "登录未成功")
        event = "success" if ok else ("timeout" if status == "timeout" else "failed")
        emit(event, detail=detail)
        return 0 if ok else 1
    except Exception as exc:
        emit("failed", detail=_detail(f"{type(exc).__name__}: {exc}", "登录进程异常"))
        return 1
    finally:
        stop.set()
        if watcher is not None:
            watcher.join(timeout=1)
        if _ACTION_FILE is not None:
            try:
                _ACTION_FILE.unlink()
            except OSError:
                pass
        _cleanup_qrcodes()


def main() -> None:
    parser = argparse.ArgumentParser(description="SAU login event bridge for the workbench")
    parser.add_argument("--platform", required=True)
    parser.add_argument("--account", default="default")
    parser.add_argument("--circuit-dir", required=True,
                        help="SAU runtime root containing cookies/ and verify_code.txt")
    parser.add_argument("--timeout-seconds", type=float, default=300.0,
                        help="服务端登录会话的 watchdog 预算；桥脚本会提前收尾并回传诊断")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--headless", dest="headless", action="store_true")
    mode.add_argument("--headed", dest="headless", action="store_false")
    parser.set_defaults(headless=True)
    args = parser.parse_args()
    with contextlib.redirect_stdout(sys.stderr):
        code = asyncio.run(_login(args.platform, args.account, args.circuit_dir,
                                  args.headless, args.timeout_seconds))
    raise SystemExit(code)


if __name__ == "__main__":
    main()
