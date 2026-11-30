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
import contextlib
import json
from pathlib import Path
import sys
import threading
from typing import Any

# 在 redirect_stdout 之前捕获，保证事件始终写到真正的 stdout。
EVENT_STREAM = sys.stdout
_EVENT_LOCK = threading.Lock()
_QR_PATHS: set[Path] = set()
_CODE_FILE: Path | None = None
_MAX_DETAIL = 600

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
    return (text or fallback)[:_MAX_DETAIL]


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
    for _ in range(max_checks):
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
        f"等待扫码登录超时（{waited // 60} 分钟）。若手机已确认仍超时，可能是风控验证，请重试。",
        account_file, qrcode_info, page.url)


async def _login(platform: str, account: str, circuit_dir: str, headless: bool) -> int:
    root = Path(circuit_dir).expanduser().resolve()
    cookies = root / "cookies"
    cookies.mkdir(parents=True, exist_ok=True)
    global _CODE_FILE
    _CODE_FILE = root / "verify_code.txt"
    account_file = cookies / f"{platform}_{account}.json"

    stop = threading.Event()
    watcher = None
    if platform not in CALLBACK_PLATFORMS:
        watcher = threading.Thread(
            target=watch_cookie_qrcodes,
            args=(cookies, f"{platform}_{account}_*login_qrcode_*.png", stop),
            daemon=True, name="sau-qrcode-watcher")
        watcher.start()

    try:
        if platform == "bilibili":
            # biliup 的登录要真实 tty 才能刷二维码，服务端无显示环境时用不了。
            emit("failed", detail="B站登录需要本机交互终端；网页暂不支持，请在服务主机本地执行 sau bilibili login")
            return 1
        if platform == "douyin":
            from uploader.douyin_uploader import main as douyin
            douyin._wait_for_douyin_login = _wait_douyin_with_code
            result = await douyin.douyin_cookie_gen(
                str(account_file), qrcode_callback=qrcode_callback, headless=headless)
        elif platform == "kuaishou":
            from uploader.ks_uploader import main as kuaishou
            result = await kuaishou.ks_setup(
                str(account_file), handle=True, return_detail=True,
                qrcode_callback=qrcode_callback, headless=headless)
        elif platform == "tencent":
            from uploader.tencent_uploader import main as tencent
            result = await tencent.tencent_setup(
                str(account_file), handle=True, return_detail=True,
                qrcode_callback=qrcode_callback, headless=headless)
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
        _cleanup_qrcodes()


def main() -> None:
    parser = argparse.ArgumentParser(description="SAU login event bridge for the workbench")
    parser.add_argument("--platform", required=True)
    parser.add_argument("--account", default="default")
    parser.add_argument("--circuit-dir", required=True,
                        help="SAU runtime root containing cookies/ and verify_code.txt")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--headless", dest="headless", action="store_true")
    mode.add_argument("--headed", dest="headless", action="store_false")
    parser.set_defaults(headless=True)
    args = parser.parse_args()
    with contextlib.redirect_stdout(sys.stderr):
        code = asyncio.run(_login(args.platform, args.account, args.circuit_dir, args.headless))
    raise SystemExit(code)


if __name__ == "__main__":
    main()
